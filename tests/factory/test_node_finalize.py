"""Preliminary node contracts, finalized by the scheduler just before the node runs.

The planner writes a rough contract with slots; the scheduler agent proposes the final one; control
code admits it only when it is more concrete or stricter, never weaker.
"""
import pytest

from jiuwenswarm.factory import final_binding, node_contract, scheduler
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.node_finalize import check_final, diff, draft_final, preliminary_problems
from jiuwenswarm.factory.store import ScopeDenied
from jiuwenswarm.factory.taskgraph import operator_patch, plan_get, plan_patch, seed_plan

from test_node_contracts import tiny_nodes, write_contract

from test_node_check import git
from test_node_kit_fixtures import RoleReviewer, complete_diff, contract_capsules, install_contract_capsules

pytestmark = pytest.mark.usefixtures('contract_capsules')

CC = 'test.build_thing'  # a real catalog capsule; the scheduler binds from the factory catalog


def preliminary_nodes():
    nodes = tiny_nodes()
    integrate = nodes['nodes'][0]
    integrate.update(
        stage='preliminary',
        node_limits=dict(turns=20, build_attempts=3),
        authority_ceiling=dict(effects=['workspace.read', 'process.exec'], workspace='read'),
        evidence_obligations=['mandatory_checks'],
        work=dict(helpful_ccs=['test.build_thing'], eligible_ccs=[CC, 'factory.node_check']),
        slots=[dict(id='bind', at='ccs', kind='ccs', from_='catalog'),
               dict(id='tolerance', at='ccs.test.build_thing.checker.tools.change.verify.inputs.tolerance', kind='number', within=[0, 5],
                    from_='the measured noise of the upstream run'),
               dict(id='concrete', at='outputs.change.criteria', kind='criteria', from_='the accepted inputs')],
        bounds={'ccs.test.build_thing.checker.tools.change.verify.inputs.expect_range': 'inside'})
    for slot in integrate['slots']:
        slot['from'] = slot.pop('from_')
    integrate['ccs'][0]['checker']['tools'][0]['inputs'] = dict(expect_range=[10, 100])
    return nodes


def prelim():
    return preliminary_nodes()['nodes'][0]


def good_final(p=None):
    final = draft_final(p or prelim())
    final['ccs'][0]['checker']['tools'][0]['inputs']['tolerance'] = 2
    final['outputs'][0]['criteria'].append('The gate reads FACTORY_THING; unset keeps stock outputs byte for byte.')
    return final


def test_a_preliminary_contract_is_valid_and_a_filled_draft_is_admitted():
    p = prelim()
    assert preliminary_problems(p) == []
    assert node_contract.problems(preliminary_nodes()) == []
    assert check_final(p, good_final(p), known_ccs={CC, 'factory.node_check'}) == []


def test_stricter_is_admitted():
    final = good_final()
    final['ccs'][0]['checker']['tools'][0]['inputs']['expect_range'] = [20, 80]        # narrower
    final['node_limits']['turns'] = 10                                 # lower
    final['node_limits']['gpu_launches'] = 1                           # a new limit
    final['authority_ceiling'] = dict(effects=['workspace.read'], workspace='none')
    final['evidence_obligations'].append('semantic_assessment')
    final['requirement_ids'].append('client_ttft_ms')
    assert check_final(prelim(), final, known_ccs={CC}) == []


def _set(path, value):
    def change(final):
        target = final
        for part in path[:-1]:
            target = target[part]
        target[path[-1]] = value
    return change


@pytest.mark.parametrize('change,message', [
    (_set(['objective'], 'Something easier.'), 'objective must stay'),
    (_set(['predecessors'], ['deliver']), 'predecessors must stay'),
    (lambda f: f['outputs'][0]['criteria'].remove('Off by default.'), 'word for word'),
    (lambda f: f['outputs'][0]['criteria'].__setitem__(0, 'Off by default, mostly.'), 'word for word'),
    (_set(['ccs', 0, 'checker', 'tools', 0, 'inputs', 'expect_range'], [5, 100]), 'may only narrow'),
    (_set(['ccs', 0, 'checker', 'tools', 0, 'inputs', 'tolerance'], 9), 'outside the allowed'),
    (lambda f: f['ccs'][0]['checker']['tools'][0]['inputs'].pop('tolerance'), 'tolerance is not filled'),
    (_set(['ccs', 0, 'checker', 'tools', 0, 'inputs', 'skip_slow_checks'], True), 'only through a slot'),
    (_set(['verifier', 'review'], False), 'requires node verifier review'),
    (_set(['ccs', 0, 'checker', 'tools', 0, 'stage'], 'fixture'), 'stage must remain at least native CC execution'),
    (_set(['node_limits', 'turns'], 40), 'exceeds the ceiling'),
    (lambda f: f['node_limits'].pop('build_attempts'), 'a ceiling stays'),
    (_set(['authority_ceiling', 'effects'], ['workspace.read', 'process.exec', 'network']), 'adds network'),
    (_set(['authority_ceiling', 'workspace'], 'write'), 'wider than read'),
    (lambda f: f['requirement_ids'].remove('C3'), 'requirement ids dropped'),
    (lambda f: f['evidence_obligations'].clear(), 'evidence obligations dropped'),
    (lambda n: n['ccs'].append(dict(cc='test.pack_thing', outputs=['change'], checker={'tools': []})), 'outside work.eligible_ccs'),
    (_set(['ccs'], []), 'ccs'),  # malformed: refused by the shape check before comparing
    (lambda f: f['outputs'][0]['criteria'].pop(), 'add at least one new concrete criterion'),
    (_set(['stage'], 'preliminary'), 'stage: final'),
    (_set(['slots'], [{'id': 'x', 'at': 'ccs', 'kind': 'ccs', 'from': 'y'}]), 'no slots or bounds'),
])
def test_weaker_is_refused(change, message):
    final = good_final()
    change(final)
    found = check_final(prelim(), final, known_ccs={CC, 'factory.node_check', 'factory.lab_manager'})
    assert any(message in f for f in found), found


def test_final_cannot_substitute_an_advisory_review():
    blocking = prelim()  # review: true
    final = good_final(blocking)
    final['verifier']['review'] = 'advisory'
    assert any('boolean' in f for f in check_final(blocking, final, known_ccs={CC}))


def test_unknown_capsules_are_refused():
    p = prelim()
    p['work'].pop('eligible_ccs')
    final = good_final(p)
    final['ccs'].append(dict(cc='made.up_capsule', outputs=['change'], checker={'tools': []}))
    assert any('No capsule made.up_capsule' in f for f in check_final(p, final, known_ccs={CC}))
    final['ccs'][-1]['cc'] = 'test.pack_thing'  # Installed, but unavailable in this admission catalog.
    assert 'ccs names unknown capsules: test.pack_thing' in check_final(p, final, known_ccs={CC})


def test_bad_slot_and_bound_declarations():
    p = prelim()
    p['slots'].append(dict(id='bad', at='ccs.test.nothing.checker.tools.change.verify.inputs.x', kind='number', **{'from': 'z'}))
    p['bounds']['node_limits.turns'] = 'lower'
    found = preliminary_problems(p)
    assert any('no checker tool test.nothing.verify' in f for f in found)
    assert any('bounds direct pinned verifier inputs only' in f for f in found)


def test_diff_names_what_changed():
    changes = {c['path'] for c in diff(prelim(), good_final())}
    assert {'stage', 'slots', 'bounds', 'ccs.test.build_thing.checker.tools.change.verify.inputs.tolerance',
            'outputs.change.criteria'} <= changes


# ---- the store: next_work, admission, finalize, reopen, repeat -----------------------------------
@pytest.fixture
def planned(store, tmp_path, monkeypatch):
    if not (tmp_path / 'contract-capsules').exists():
        install_contract_capsules(tmp_path, monkeypatch)
    store.create_task(dict(task_id='pf', objective='o', contract_id=write_contract(tmp_path, preliminary_nodes()),
                           constraints={}))
    seed_plan(store, store.get_task('pf'))
    store.advance_decision('pf', 0, {'hypothesis': 'work the planned nodes'})
    return store


def test_a_preliminary_node_waits_for_the_scheduler(planned):
    work = scheduler.next_work(planned, 'pf')
    assert [i['node_id'] for i in work['to_finalize']] == ['integrate'] and not work['runnable']
    assert 'scheduler to finalize' in work['waiting']['integrate']
    with pytest.raises(ValueError, match='preliminary node contract'):
        with scheduler.admitted(planned, 'pf', 'builder.submit', {'node_id': 'integrate'}):
            pass
    brief = scheduler.finalize_brief(planned, 'pf', 'integrate')
    assert brief['preliminary']['stage'] == 'preliminary' and brief['draft_final']['stage'] == 'final'
    assert set(brief['capsules']) <= {CC, 'factory.node_check'} and CC in brief['capsules']


def test_restricted_actor_release_needs_a_separately_runnable_checker(store, tmp_path, contract_capsules):
    import json
    import shutil
    import yaml
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import cc_selection, scheduler_actions

    actor = 'test.pack_thing'
    image = 'sha256:' + 'a' * 64
    nodes = preliminary_nodes()
    nodes['nodes'][0]['work']['eligible_ccs'].append(actor)
    store.create_task(dict(task_id='checker', objective='Check the selected actor',
                           contract_id=write_contract(tmp_path, nodes), constraints={}))
    seed_plan(store, store.get_task('checker'))
    store.advance_decision('checker', 0, {'hypothesis': 'Run the selected capsule with an independent check'})
    bundle = tmp_path / 'patched'
    shutil.copytree(contract_capsules / 'thing', bundle)
    path = bundle / 'cc.yaml'
    declaration = yaml.safe_load(path.read_text())
    declaration.update(id=actor, version='1.0.1')
    declaration['capabilities']['run'] = dict(does='Produce the candidate', changes=['process.exec'])
    path.write_text(yaml.safe_dump(declaration))
    roles = json.loads((bundle / 'roles.json').read_text())
    roles['capabilities']['run'] = {'kind': 'tool', 'for': 'actor'}
    (bundle / 'roles.json').write_text(json.dumps(roles))
    host = Host(store.home / 'ccstore')
    release = host.prepare(bundle, native_runner=('run', image))
    pin = dict(cc=actor, release=release, version='1.0.1', capabilities=['run'], folder=str(host.release(release)[1]))
    registration = scheduler.host_record(store, 'checker', cc_selection.KIND,
        dict(pin, qualification={'native_runner_image': image}), **cc_selection.PROVENANCE, limitations='Test selection')
    scheduler.host_record(store, 'checker', scheduler_actions.CC_RESOLVED_KIND,
        dict(node_id='integrate', request_id='fixture-request', selected=dict(pin, registration=registration['obs_id'])),
        by='scheduler', module='scheduler_actions', limitations='Test resolution')

    final = good_final(nodes['nodes'][0])
    tools = [dict(tool=actor + '.verify', outputs=['change'], stage='native CC execution')]
    final['ccs'].append(dict(cc=actor, outputs=['change'], checker={'tools': tools}))
    final['work']['capability'] = actor + '.run'
    brief = scheduler.finalize_brief(store, 'checker', 'integrate')
    assert brief['capsules'][actor]['checker_tools_by_output']['change'] == []
    assert brief['capsules'][CC]['checker_tools_by_output']['change']
    rehearsal = scheduler.preview_proposal(store, 'checker', 'integrate', final, 'Exercise the native release')
    refused = scheduler.finalize(store, 'checker', 'integrate', final, 'Use the checker on the actor release')
    assert not rehearsal['validated'] and not refused['admitted']
    for result in (rehearsal, refused):
        assert any('Checker verify cannot run on pinned release ' + release in p for p in result['problems'])
    assert not scheduler.recorded_finals(store, 'checker')
    tools.clear()
    admitted = scheduler.finalize(store, 'checker', 'integrate', final, 'Use the independent checker capsule')
    assert admitted['admitted'], admitted


def test_refused_then_admitted(planned):
    weak = good_final()
    weak['ccs'][0]['checker']['tools'][0]['inputs']['expect_range'] = [1, 1000]
    result = scheduler.finalize(planned, 'pf', 'integrate', weak, 'try a looser range')
    assert not result['admitted'] and any('may only narrow' in p for p in result['problems'])
    brief = scheduler.finalize_brief(planned, 'pf', 'integrate')
    assert brief['refusals'][0]['problems'] == result['problems'] and brief['refusals'][0]['by'] == 'scheduler-agent'
    assert brief['resources'] == {} and brief['constraints'] == {}
    assert scheduler.next_work(planned, 'pf')['to_finalize']  # nothing changed

    final = good_final()
    result = scheduler.finalize(planned, 'pf', 'integrate', final, 'tolerance 2 from the upstream noise')
    assert result['admitted'] and any(c['path'].endswith('.inputs.tolerance') for c in result['diff'])
    work = scheduler.next_work(planned, 'pf')
    item = next(i for i in work['runnable'] if i['node_id'] == 'integrate')
    assert item['bound_ccs'] == [CC] and item['final_contract'] == result['digest'] and not work['to_finalize']
    node = next(n for n in plan_get(planned, 'pf')['nodes'] if n['node_id'] == 'integrate')
    assert node['check'] == node_contract.check_spec(final)
    assert scheduler.effective_contract(planned, 'pf', node, node_contract.for_task(planned.get_task('pf')))[0] == final
    with pytest.raises(ValueError, match='already has a final'):
        scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'again')


def test_preview_records_a_checked_proposal_without_admission(planned):
    before = plan_get(planned, 'pf')['rev']
    result = scheduler.preview_proposal(planned, 'pf', 'integrate', good_final(), 'measured tolerance')
    assert result['validated'] and not result['admitted']
    assert plan_get(planned, 'pf')['rev'] == before
    assert not scheduler.recorded_finals(planned, 'pf')
    assert not scheduler.preview_proposal(planned, 'pf', 'integrate', prelim(), 'incomplete')['validated']


def test_agents_cannot_set_a_final_contract(planned):
    rev = plan_get(planned, 'pf')['rev']
    with pytest.raises(ValueError):
        plan_patch(planned, 'pf', {'update': [dict(node_id='integrate', final_contract='x')]}, rev, 1)
    node = next(n for n in plan_get(planned, 'pf')['nodes'] if n['node_id'] == 'integrate')
    with pytest.raises(ValueError, match='Only the scheduler'):
        plan_patch(planned, 'pf', {'add': [dict(node_id='i2', kind='integrate', title='x', node_contract='integrate',
                                                check=node['check'], final_contract='x')]}, rev, 1)
    with pytest.raises(ScopeDenied, match='reserved for the host'):
        planned.scoped('pf').append_observation('pf', dict(kind='node_contract_final', values={}))
    with pytest.raises(ScopeDenied, match='reserved for the host'):  # only the operator imports prior artifacts
        planned.scoped('pf').append_observation('pf', dict(kind='prior_artifact', values={'key': 'q2_pack'}))


def test_a_reopened_node_needs_a_final_from_the_new_generation(planned):
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600)['token']
    first = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first', turn=turn)
    assert first['admitted'], first
    old = final_binding.current_final(planned, 'pf', 'integrate')
    rev = plan_get(planned, 'pf')['rev']
    plan_patch(planned, 'pf', {'update': [dict(node_id='integrate', state='failed', reason='verifier failed')]}, rev, 1)
    operator_patch(planned, 'pf', 'reopen', 'integrate', 'try again')
    assert [i['node_id'] for i in scheduler.next_work(planned, 'pf')['to_finalize']] == ['integrate']
    assert final_binding.current_final(planned, 'pf', 'integrate') is None
    stale = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'stale proposal', turn=turn)
    assert not stale['admitted'] and stale['outcome'] == 'stale'
    assert any('reopened since this turn' in problem for problem in stale['problems'])

    fresh = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600)['token']
    again = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'operator requested a rerun', turn=fresh)
    assert again['admitted'] and again['digest'] == first['digest'], again
    current = final_binding.current_final(planned, 'pf', 'integrate')
    assert current['generation'] > old['generation'] and current['record_id'] != old['record_id']


def test_only_the_scheduler_role_proposes(planned, monkeypatch):
    packet = {'inputs': {'node_id': 'integrate', 'final': good_final(), 'rationale': 'r'}}
    monkeypatch.delenv('FACTORY_AGENT_ROLE', raising=False)
    monkeypatch.delenv('FACTORY_SCHEDULER_TURN', raising=False)
    with pytest.raises(ScopeDenied):
        dispatch(planned.scoped('pf'), 'pf', 'scheduler.propose', packet)
    monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
    with pytest.raises(ScopeDenied, match='turn token'):  # the scheduler role alone no longer admits a proposal
        dispatch(planned.scoped('pf'), 'pf', 'scheduler.propose', packet)
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=600)['token'])
    assert dispatch(planned.scoped('pf'), 'pf', 'scheduler.propose', packet)['result']['admitted']


def test_the_controller_runs_the_scheduler_before_the_worker(planned, tmp_path):
    calls = []

    def runner(home, task_id, node_id, attempt=1):
        calls.append((node_id, attempt))
        if attempt == 2:
            scheduler.finalize(planned, task_id, node_id, good_final(), 'second try')

    controller = Controller(store=planned, facade=object(), scheduler=runner)
    state = {}
    assert controller._finalize_pending('pf', state) == []
    assert calls == [('integrate', 1), ('integrate', 2)]
    assert not scheduler.next_work(planned, 'pf')['to_finalize']


def test_the_controller_pauses_when_the_scheduler_cannot_finalize(planned):
    controller = Controller(store=planned, facade=object(), scheduler=lambda *a, **k: None)
    assert controller._finalize_pending('pf', {}) == ['integrate']


def measured_nodes():
    """tiny_nodes plus a preliminary paired-accuracy measurement with a bounded margin before delivery."""
    nodes = tiny_nodes()
    measure = dict(
        node_id='measure_accuracy', kind='measure', stage='preliminary',
        objective='Measure the paired accuracy loss of the candidate against the base on a fixed question set.',
        requirement_ids=['A'], predecessors=['build'], inputs=[{'name': 'sources', 'from': 'build.sources'}],
        outputs=[dict(name='accuracy', kind='evidence', criteria=[
            'The paired interval of the loss has its upper bound below 5 points.'])],
        evidence_obligations=['mandatory_checks'], node_limits=dict(turns=20, time_s=21600, gpu_launches=6),
        authority_ceiling=dict(effects=['workspace.read', 'process.exec'], workspace='read'),
        work=dict(helpful_ccs=['eval.paired_accuracy'], capability='eval.paired_accuracy.verify',
                  eligible_ccs=['eval.paired_accuracy', 'factory.lab_manager']),
        ccs=[dict(cc='eval.paired_accuracy', outputs=['accuracy'], checker={'tools': [dict(tool='eval.paired_accuracy.verify',
                        stage='runtime acceptance', inputs=dict(margin_pts=5, min_letter_mass=0.5), outputs=['accuracy'])]})], verifier=dict(review=True),
        hands_to='deliver',
        slots=[dict(id='bind', at='ccs', kind='ccs', **{'from': 'catalog'}),
               dict(id='checkpoints', at='outputs.accuracy.criteria', kind='criteria',
                    **{'from': 'the time left and the measured seconds per question'})],
        bounds={'ccs.eval.paired_accuracy.checker.tools.accuracy.verify.inputs.margin_pts': 'lower',
                'ccs.eval.paired_accuracy.checker.tools.accuracy.verify.inputs.min_letter_mass': 'higher'})
    nodes['nodes'].insert(2, measure)
    nodes['nodes'][3]['predecessors'] = ['build', 'measure_accuracy']
    return nodes


def test_a_preliminary_accuracy_bound_refuses_a_looser_margin():
    """Never weaker: a final contract may tighten a lower-bounded margin, not loosen it."""
    nodes = measured_nodes()
    assert node_contract.problems(nodes) == []
    prelim = next(n for n in nodes['nodes'] if n['node_id'] == 'measure_accuracy')
    final = draft_final(prelim)
    final['outputs'][0]['criteria'].append('Checkpoints at 50, 100, 160, 250 and 430 questions.')
    assert check_final(prelim, final) == []
    final['ccs'][0]['checker']['tools'][0]['inputs']['margin_pts'] = 4
    assert check_final(prelim, final) == []
    final['ccs'][0]['checker']['tools'][0]['inputs']['margin_pts'] = 8
    found = check_final(prelim, final)
    assert found and all('margin_pts' in f for f in found), found
    final['ccs'][0]['checker']['tools'][0]['inputs'].update(margin_pts=5, min_letter_mass=0.4)
    found = check_final(prelim, final)
    assert found and all('min_letter_mass' in f for f in found), found


def test_the_brief_carries_what_accepted_upstream_checks_measured(planned, tmp_path, contract_capsules):
    tool = contract_capsules / 'thing' / 'run.py'
    detail = 'The candidate has no BAD marker. ' + 'Fixture diagnostic. ' * 25
    source = tool.read_text()
    assert 'detail=""' in source
    tool.write_text(source.replace('detail=""', f'detail={detail!r}'))
    result = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'check the source change')
    assert result['admitted'], result
    checkout = tmp_path / 'checkout'
    checkout.mkdir()
    git(checkout, 'init', '-q')
    (checkout / 'a.c').write_text('int a;\n')
    git(checkout, 'add', 'a.c')
    git(checkout, 'commit', '-qm', 'base')
    (checkout / 'a.c').write_text('int a = 1;\n')
    checks = NodeChecks(planned, reviewer=RoleReviewer(), ccs_roots=[contract_capsules])
    accepted_ids, verdict = complete_diff(checks, 'pf', checkout)

    # Standalone observations, even a newer claimed pass, cannot close a v2 node.
    entry = dict(name='change', kind='diff', verifier=f'{CC}.verify', stage='native CC execution')
    stray = []
    for passed in (False, True):
        obs = planned.append_observation('pf', dict(kind='node_check', host_run=dict(by='test'), values=dict(
            node_id='integrate', output='change', entry=entry, state='finished', passed=passed,
            verifier=dict(cc=CC, capability='verify', stage_reached='native CC execution',
                          checks=[dict(name='unaccepted', status='pass' if passed else 'fail', detail='Stray check')]))))
        stray.append(obs['obs_id'])
    assert scheduler.accepted_checks(planned, 'pf', 'integrate') == {}
    rev = plan_get(planned, 'pf')['rev']
    with pytest.raises(ValueError, match='cite .* to close this node') as refused:
        plan_patch(planned, 'pf', {'update': [dict(node_id='integrate', state='done', evidence_ids=stray)]}, rev, 1)
    assert accepted_ids[0] in str(refused.value)
    plan_patch(planned, 'pf', {'update': [dict(node_id='integrate', state='done', evidence_ids=accepted_ids)]}, rev, 1)
    found = scheduler.accepted_checks(planned, 'pf', 'integrate')
    assert list(found) == ['change']
    assert found['change']['check'] == verdict['obs_id']
    assert found['change']['signoffs'] == {CC: accepted_ids[0]}
    assert found['change']['checks'] == [
        dict(cc=CC, tool=f'{CC}.verify', stage_reached='native CC execution', name='no_bad_marker',
             status='pass', detail=detail[:300])
    ]
    upstream = scheduler.finalize_brief(planned, 'pf', 'build')['upstream']['integrate']
    assert upstream['accepted_checks']['change']['checks'][0]['detail'] == detail
    assert scheduler.accepted_checks(planned, 'pf', 'other') == {}


def test_the_brief_lists_operator_inputs_recorded_on_the_run(planned):
    planned.append_observation('pf', dict(kind='operator_input', host_run=dict(by='operator import'), values=dict(
        key='earlier_accuracy_timing', path='/x/run.log', sha256='ab' * 32, bytes=10, how='an earlier run',
        results='about 6.3 s per question' + ' x' * 500)))
    brief = scheduler.finalize_brief(planned, 'pf', 'integrate')
    item = brief['operator_inputs']['earlier_accuracy_timing']
    # The scheduler sees the whole result (up to the brief's record bound), not a 600-character summary.
    assert item['how'] == 'an earlier run' and item['results'] == 'about 6.3 s per question' + ' x' * 500


def test_retire_needs_a_contract_revision_and_unlinks_the_node(planned):
    from jiuwenswarm.factory.taskgraph import operator_patch, _apply_operator
    with pytest.raises(ValueError, match='still in the task contract'):
        operator_patch(planned, 'pf', 'retire', 'integrate', 'moved to the lab')
    nodes = {'a': dict(node_id='a', state='proposed', depends_on=[]), 'b': dict(node_id='b', state='proposed', depends_on=['a'], hold='step')}
    from jiuwenswarm.factory import taskgraph
    original = taskgraph._validate
    taskgraph._validate = lambda *a, **k: None
    try:
        _apply_operator(nodes, {'retire': [dict(node_id='b', reason='moved to the lab')]})
        _apply_operator(nodes, {'retire': [dict(node_id='a', reason='moved to the lab')]})
    finally:
        taskgraph._validate = original
    assert nodes['b']['state'] == 'cancelled' and 'hold' not in nodes['b'] and nodes['b']['reason'].startswith('retired by operator')
    assert nodes['b']['depends_on'] == [] and nodes['a']['state'] == 'cancelled'
