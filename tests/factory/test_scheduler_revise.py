"""After a failed check the scheduler reruns the node with its own judgement: a revised final with a brief for the
worker, a capsule request, or a replan. Control code bounds every action. Fake runners only; no model calls."""
import json
import sys
from tempfile import mkdtemp

import pytest
import yaml

from jiuwenswarm.factory import halt_policy, run_pause, scheduler, scheduler_actions
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.final_binding import release_digest
from jiuwenswarm.factory.store import ScopeDenied
from jiuwenswarm.factory.taskgraph import plan_get, seed_plan

from test_node_contracts import write_contract
from test_node_finalize import CC, good_final, preliminary_nodes
from test_node_kit_fixtures import RoleReviewer, contract_capsules


@pytest.fixture
def failing(store, tmp_path, contract_capsules):
    store.create_task(dict(task_id='rv', objective='o', contract_id=write_contract(tmp_path, preliminary_nodes()),
                           constraints={'scheduler': {'max_node_attempts': 2}}))
    seed_plan(store, store.get_task('rv'))
    store.advance_decision('rv', 0, {'hypothesis': 'h'})
    assert scheduler.finalize(store, 'rv', 'integrate', good_final(), 'first final')['admitted']
    return store


def fail(store, task_id='rv', node_id='integrate'):
    from pathlib import Path
    from jiuwenswarm.factory.node_check import NodeChecks
    from test_node_check import git

    checkout = Path(mkdtemp(dir=store.home))
    git(checkout, 'init', '-q')
    git(checkout, 'commit', '--allow-empty', '-qm', 'fixture base')
    (checkout / 'change.c').write_text('int gate_off(void) { return 1; }\n')

    class RejectNode(RoleReviewer):
        def __call__(self, prompt, *, role, workspace):
            if role == 'checker':
                return super().__call__(prompt, role=role, workspace=workspace)
            return json.dumps(dict(verdict='fail', outputs=[
                dict(output='change', status='fail', evidence='Stock output changed with the gate unset')],
                issues=[]))

    checks = NodeChecks(store, reviewer=RejectNode())
    candidates = {'change': {'checkout': str(checkout)}}
    part = checks.start(task_id, node_id, f'cc:{CC}', candidates=candidates,
                        step_claim='Check the candidate diff', background=False)
    assert part['passed'], part
    result = checks.start(task_id, node_id, 'node', candidates=candidates, background=False)
    assert result['outcome'] == 'fail', result
    return result['obs_id']


def node(store, node_id='integrate', task_id='rv'):
    return next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)


def revised_final(lower=20):
    final = good_final()
    final['ccs'][0]['checker']['tools'][0]['inputs']['expect_range'] = [lower, 80]
    final['briefing'] = {'summary': 'Gate the fill path, not the matmul.',
                         'pitfalls': ['The last attempt changed stock output with the gate unset.']}
    return final


def test_a_failed_check_gets_a_revised_final_and_a_worker_brief(failing):
    check = fail(failing)
    first = node(failing)['final_contract']
    calls = []

    def runner(home, task_id, node_id, attempt=1, turn=None, mode='finalize', check_id=None):
        calls.append((mode, check_id))
        brief = scheduler.finalize_brief(failing, task_id, node_id)
        assert brief['failure']['failed_check'] == check and brief['current_final']['stage'] == 'final'
        assert brief['failure']['attempts_used'] == 1 and brief['failure']['max_attempts'] == 2
        result = scheduler_actions.revise_final(failing, task_id, node_id, revised_final(), 'tighten the range; gate first',
                                                dict(what_failed='gate_off failed: stock output changed',
                                                     what_to_change='keep the unset path byte for byte',
                                                     evidence_ids=[check], cc_sections=[dict(cc=CC, path='METHOD.md')]),
                                                turn=turn)
        assert result['admitted'] and result['revision'] == 2
        return 0
    controller = Controller(store=failing, facade=object(), scheduler=runner)
    assert controller._revise_failed('rv', {}) == ['integrate'] and calls == [('revise', check)]
    after = node(failing)
    assert after['final_contract'] != first and after['state'] == 'proposed' and after.get('checks_after')
    assert [o['outcome'] for o in scheduler.turn_outcomes(failing, 'rv')] == ['revised']
    finals = scheduler.recorded_finals(failing, 'rv')
    assert finals[-1]['revision'] == 2 and finals[-1]['previous_digest'] == first and finals[-1]['failed_check'] == check
    chain = scheduler_actions.revisions(failing, 'rv', 'integrate')
    assert chain[0]['previous_digest'] == first and chain[0]['reason'] == 'tighten the range; gate first'
    item = next(i for i in scheduler.next_work(failing, 'rv')['runnable'] if i['node_id'] == 'integrate')
    assert item['worker_brief']['what_to_change'] == 'keep the unset path byte for byte' and item['worker_brief']['revision'] == 2
    assert 'worker_brief' in scheduler.brief(scheduler.next_work(failing, 'rv'))['runnable'][0]
    assert scheduler_actions.failures(failing, 'rv') == []  # the failed check belongs to the earlier attempt
    assert not [h for h in halt_policy.find(failing, 'rv', plan_get(failing, 'rv')['nodes'], failing.get_task('rv'))
                if h['node_id'] == 'integrate']


def test_a_revision_is_never_weaker_never_a_repeat_and_never_a_pass(failing):
    check = fail(failing)
    checks_before = failing._db.execute("SELECT COUNT(*) FROM observations WHERE kind='node_check'").fetchone()[0]
    weak = revised_final()
    weak['ccs'][0]['checker']['tools'][0]['inputs']['expect_range'] = [1, 1000]
    result = scheduler_actions.revise_final(failing, 'rv', 'integrate', weak, 'looser range')
    assert not result['admitted'] and any('may only narrow' in p for p in result['problems'])
    same = scheduler_actions.revise_final(failing, 'rv', 'integrate', good_final(), 'again')
    assert not same['admitted'] and 'repeats a final' in same['problems'][0]
    bad_brief = scheduler_actions.revise_final(failing, 'rv', 'integrate', revised_final(), 'r',
                                               dict(what_failed='x', what_to_change='y', evidence_ids=['nope']))
    assert bad_brief['outcome'] == 'malformed' and any('no record nope' in p for p in bad_brief['problems'])
    unpinned = revised_final()
    unpinned['ccs'][0]['checker']['tools'][0]['inputs']['skip_slow_checks'] = True  # a verifier input change the contract does not allow
    assert not scheduler_actions.revise_final(failing, 'rv', 'integrate', unpinned, 'r')['admitted']
    assert failing._db.execute("SELECT COUNT(*) FROM observations WHERE kind='node_check'").fetchone()[0] == checks_before
    assert node(failing)['state'] != 'done' and scheduler_actions.latest_failure(failing, 'rv', node(failing))['obs_id'] == check


def test_a_revision_needs_a_failed_check(failing):
    with pytest.raises(ValueError, match='no failed check'):
        scheduler_actions.revise_final(failing, 'rv', 'integrate', revised_final(), 'r')


def test_the_attempt_limit_stops_revisions_and_halts_the_run(failing):
    fail(failing)
    assert scheduler_actions.revise_final(failing, 'rv', 'integrate', revised_final(), 'second attempt')['admitted']
    check = fail(failing)  # the node runs again under its revised final and fails again
    calls = []
    controller = Controller(store=failing, facade=object(), scheduler=lambda *a, **k: calls.append(a))
    state = {}
    assert controller._revise_failed('rv', state) == [] and calls == []
    assert state['parallel_stuck'] == {'integrate': 'cap'}
    assert not scheduler.turn_outcomes(failing, 'rv')
    (_, stopped, _), = scheduler._host_records(failing, 'rv', 'scheduler_gave_up')
    assert (stopped['mode'], stopped['reason'], stopped['check_id']) == ('revise', 'cap', check)
    refused = scheduler_actions.revise_final(failing, 'rv', 'integrate', revised_final(25), 'third')
    assert refused['outcome'] == 'owner_decision_needed' and 'used its 2 attempts' in ' '.join(refused['problems'])
    halts = halt_policy.find(failing, 'rv', plan_get(failing, 'rv')['nodes'], failing.get_task('rv'))
    assert any(h['key'].startswith('attempts:integrate:') for h in halts)


def test_an_unqualified_capsule_release_cannot_clear_a_request_hold(failing, monkeypatch, contract_capsules):
    check = fail(failing)
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)

    def runner(home, task_id, node_id, attempt=1, turn=None, mode='finalize', check_id=None):
        result = scheduler_actions.request_cc(failing, task_id, node_id, dict(
            kind='fix', target=dict(cc=CC), evidence_ids=[check_id], why='its verifier cannot see the unset path'),
            turn=turn)
        assert result['admitted']
        return 0
    controller = Controller(store=failing, facade=object(), scheduler=runner)
    assert controller._revise_failed('rv', {}) == ['integrate']
    held = node(failing)
    request, = scheduler_actions.open_cc_requests(failing, 'rv')
    assert held['hold'] == scheduler_actions.AWAITING_CC + request['obs_id']
    assert request['evidence_ids'] == [check]
    assert [o['outcome'] for o in scheduler.turn_outcomes(failing, 'rv')] == ['cc_requested']
    assert 'its verifier cannot see the unset path' in (failing.home / 'CC_REQUESTS.md').read_text()
    assert scheduler_actions.poll_cc_requests(failing, 'rv') == []  # nothing new yet
    declaration = contract_capsules / 'thing/cc.yaml'
    manifest = yaml.safe_load(declaration.read_text())
    major, minor, patch = manifest['version'].split('.')
    manifest['version'] = f'{major}.{minor}.{int(patch) + 1}'
    declaration.write_text(yaml.safe_dump(manifest, sort_keys=False))
    assert release_digest(declaration.parent) != request['target_release']
    assert scheduler_actions.poll_cc_requests(failing, 'rv') == []
    after = node(failing)
    assert after['hold'] == held['hold'] and after['final_contract'] == held['final_contract']
    assert scheduler_actions.open_cc_requests(failing, 'rv') == [request]
    work = scheduler.next_work(failing, 'rv')
    assert not work['to_finalize'] and not work['runnable']
    assert held['hold'] in work['waiting']['integrate']


def test_a_capsule_request_goes_to_a_configured_cc_factory(failing, monkeypatch, tmp_path):
    check = fail(failing)
    out = tmp_path / 'request.json'
    monkeypatch.setenv('FACTORY_CC_FACTORY', f'{sys.executable} -c "import sys,pathlib;'
                                             f'pathlib.Path(r\'{out}\').write_text(sys.stdin.read())"')
    result = scheduler_actions.request_cc(failing, 'rv', 'integrate', dict(
        kind='new', target={'cc': 'test.unset_gate_checker'}, capability='a fixture checker for the unset gate path',
        evidence_ids=[check], why='none exists'))
    assert result['admitted'], result
    assert result['sent']['returncode'] == 0
    assert scheduler_actions.poll_cc_requests(failing, 'rv') == []
    assert node(failing)['hold'] == scheduler_actions.AWAITING_CC + result['request_id']
    with pytest.raises(ValueError, match=f'held by the operator: .*{result["request_id"]}'):
        with scheduler.admitted(failing, 'rv', 'builder.submit', {'node_id': 'integrate', 'idem_key': 'k'}):
            pytest.fail('dispatched work while a capsule request was pending')
    sent = json.loads(out.read_text())
    assert sent['target'] == {'cc': 'test.unset_gate_checker'}
    assert sent['kind'] == 'new' and sent['task_id'] == 'rv' and sent['request_id'] == result['request_id']
    bad = scheduler_actions.request_cc(failing, 'rv', 'integrate', dict(kind='fix', target=dict(cc='made.up'),
                                                                        evidence_ids=[check], why='w'))
    assert not bad['admitted'] and any('catalog' in p for p in bad['problems'])


def replanner(task, contract, node_contracts, request):
    replanner.seen = request
    return {'contract_revision': 'rv-replanned'}


def test_a_replan_pauses_the_run_and_goes_to_the_planner_seam(failing, monkeypatch):
    check = fail(failing)
    monkeypatch.delenv('FACTORY_REPLANNER', raising=False)
    result = scheduler_actions.request_replan(failing, 'rv', 'integrate', 'the node mixes two changes; split it',
                                              [check])
    assert result['admitted'] and run_pause.current(failing, 'rv')['by'] == 'scheduler-agent'
    assert scheduler_actions.run_replans(failing, 'rv')[0]['outcome'] == 'surfaced'
    assert 'split it' in (failing.home / 'REPLAN.md').read_text()
    assert scheduler_actions.run_replans(failing, 'rv') == []  # once per request
    applied = []
    from jiuwenswarm.factory import taskgraph
    monkeypatch.setattr(taskgraph, 'operator_revise',
                        lambda store, task_id, reason, **kw: applied.append((reason, kw)) or {'rev': 99})
    monkeypatch.setenv('FACTORY_REPLANNER', 'test_scheduler_revise:replanner')
    scheduler_actions.request_replan(failing, 'rv', 'integrate', 'a node is missing', [check])
    done = scheduler_actions.run_replans(failing, 'rv')
    assert done[0]['outcome'] == 'revised' and applied[0][1] == {'contract_revision': 'rv-replanned'}
    assert replanner.seen['reason'] == 'a node is missing' and run_pause.current(failing, 'rv')  # the operator resumes


def test_only_the_scheduler_with_a_turn_acts_through_the_api(failing, monkeypatch):
    check = fail(failing)
    packet = {'inputs': {'node_id': 'integrate', 'final': revised_final(), 'rationale': 'r'}}
    monkeypatch.delenv('FACTORY_AGENT_ROLE', raising=False)
    with pytest.raises(ScopeDenied):
        dispatch(failing.scoped('rv'), 'rv', 'scheduler.revise', packet)
    monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
    monkeypatch.delenv('FACTORY_SCHEDULER_TURN', raising=False)
    with pytest.raises(ScopeDenied, match='turn token'):
        dispatch(failing.scoped('rv'), 'rv', 'scheduler.revise', packet)
    turn = scheduler.issue_turn(failing, 'rv', 'integrate', 1, deadline_s=600, mode='revise', check_id=check)
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
    assert dispatch(failing.scoped('rv'), 'rv', 'scheduler.revise', packet)['result']['admitted']
