"""Scheduler decisions survive controller restarts and keep their evidence."""
import asyncio
import json
import shutil
import sys

import pytest
import yaml

from jiuwenswarm.factory import halt_policy, run_pause, scheduler, scheduler_actions as actions
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.taskgraph import plan_get

from test_cc_selection import SOURCE, POLICY, UNIT, CC as PREFILL_CC
from test_cc_qualification import pair_v2
from test_node_finalize import CC, good_final, planned
from test_node_contracts import write_contract
from test_node_kit_fixtures import contract_capsules
from test_operator_revise import v1, v2, write
from test_scheduler_revise import fail, failing, node, revised_final


def records(store, kind, task='rv'):
    return [v for _, v, _ in scheduler._host_records(store, task, kind)]


@pytest.mark.parametrize('parallel', [1, 2])
@pytest.mark.parametrize(('mode', 'reason'), [('finalize', 'tries'), ('finalize', 'budget'),
                                              ('revise', 'tries'), ('revise', 'budget'), ('revise', 'cap')])
def test_scheduler_records_one_give_up(planned, monkeypatch, parallel, mode, reason):
    task = 'pf'
    planned._db.execute('UPDATE tasks SET budget=?, constraints=? WHERE task_id=?',
                        (json.dumps(dict(max_turns=5, wall_clock_s=30 if reason == 'budget' else 600)),
                         json.dumps(dict(parallel=dict(max_nodes=parallel),
                                         scheduler=dict(max_node_attempts=1 if reason == 'cap' else 3))), task))
    if mode == 'revise':
        assert scheduler.finalize(planned, task, 'integrate', good_final(), 'first')['admitted']
        fail(planned, task)
    monkeypatch.setattr('jiuwenswarm.factory.controller.configure_agent', lambda *args: None)
    controller = Controller(store=planned, facade=object(), scheduler=lambda *args: None)
    for _ in range(2):
        status = asyncio.run(controller.run(task))
        assert status['outcome'] == 'paused'
        assert controller._load(task)['parallel_stuck']['integrate'] == reason
        gave_up, = records(planned, 'scheduler_gave_up', task)
        assert (gave_up['node_id'], gave_up['mode'], gave_up['reason']) == ('integrate', mode, reason)
        assert gave_up['last_turn_outcome'] == ('no_proposal' if reason == 'tries' else None)
    if reason == 'tries':
        if mode == 'finalize':
            result = scheduler.finalize(planned, task, 'integrate', good_final(), 'operator supplied final')
        else:
            result = actions.revise_final(planned, task, 'integrate', revised_final(), 'operator repaired final')
        assert result['admitted']

        async def worker(request):
            controller.pause(task, 'worker received repaired final')
            yield {'event': 'chat.final'}

        controller.facade = worker
        assert 'worker received repaired final' in asyncio.run(controller.run(task))['stop_reason']
        assert 'integrate' not in controller._load(task)['parallel_stuck']


def test_operator_revise_clears_only_affected_stuck_nodes(store, tmp_path, contract_capsules):
    from jiuwenswarm.factory.taskgraph import seed_plan
    document = v1()
    document['nodes'][1]['ccs'][0]['checker']['tools'][0]['stage'] = 'native CC execution'
    path = write_contract(tmp_path, document)
    store.create_task(dict(task_id='rv', objective='operator revision', contract_id=path))
    seed_plan(store, store.get_task('rv'))
    c = Controller(store=store)
    state = c._load('rv')
    state['parallel_stuck'] = {'port': 'tries', 'deliver': 'cap'}
    c._save('rv', state)
    write(path, v2())
    assert c.revise('rv', 'replace port')['applied']
    assert c._load('rv')['parallel_stuck'] == {'deliver': 'cap'}


def request(store, kind, cc):
    packet = dict(kind=kind, capability='fixture checker', evidence_ids=[fail(store)], why='needs fixture checking')
    if cc is not None:
        packet['target'] = {'cc': cc}
    return actions.request_cc(store, 'rv', 'integrate', packet)


def prefill_registration(store, root, *, existing):
    """Freeze a real prefill release and its qualification before requesting it."""
    from jiuwenswarm.ccv2.ccv2 import Host, load
    from jiuwenswarm.factory import cc_qualification, cc_selection

    if existing:
        shutil.copytree(SOURCE, root / SOURCE.name)
    candidate = root.parent / 'candidate'
    shutil.copytree(SOURCE, candidate)
    manifest = candidate / 'cc.yaml'
    declaration = load(manifest)
    prefix, patch = declaration['version'].rsplit('.', 1)
    declaration['version'] = f'{prefix}.{int(patch) + 1}'
    manifest.write_text(yaml.safe_dump(declaration, sort_keys=False))
    release = Host(store.home / 'ccstore').prepare(candidate)
    policy = dict(id=POLICY, release=release, capabilities=['apply'], required_units=[UNIT],
                  allowed_effects=['process.exec'])
    constraints = store.get_task('rv')['constraints']
    constraints['cc_qualification'] = dict(policies=[policy])
    store._db.execute('UPDATE tasks SET constraints=? WHERE task_id=?', (json.dumps(constraints), 'rv'))

    def register(request_id):
        observed = store.append_observation('rv', dict(kind='profile_pair', values=pair_v2(1024)))
        verification = cc_qualification.verify_unit(store, 'rv', release, UNIT, observed['obs_id'])
        return cc_selection.register(store, 'rv', request_id, POLICY, [verification['observation_id']])
    return register


def test_new_request_needs_a_specific_missing_capsule(failing, monkeypatch, contract_capsules):
    register = prefill_registration(failing, contract_capsules, existing=False)
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    assert not request(failing, 'new', None)['admitted']
    assert not request(failing, 'new', CC)['admitted']
    result = request(failing, 'new', PREFILL_CC)
    assert result['admitted']
    dispatch, = records(failing, 'cc_request_dispatch')
    assert dispatch['target'] == 'operator' and dispatch['request_id'] == result['request_id']
    assert f'awaiting capsule {PREFILL_CC}' in run_pause.current(failing, 'rv')['reason']
    pending, = actions.open_cc_requests(failing, 'rv')
    assert pending['deadline'] - pending['at'] == actions.CC_REQUEST_DEADLINE_S == 21600
    catalog = scheduler.catalog()
    monkeypatch.setattr(scheduler, 'catalog', lambda: catalog)
    catalog['test.unrelated'] = {}
    assert actions.poll_cc_requests(failing, 'rv') == []
    register(result['request_id'])
    assert actions.poll_cc_requests(failing, 'rv')[0]['request_id'] == result['request_id']
    assert not node(failing).get('hold')


@pytest.mark.parametrize('kind', ['fix', 'revise'])
def test_only_a_registered_release_resolves_a_release_request(failing, monkeypatch, kind, contract_capsules):
    register = prefill_registration(failing, contract_capsules, existing=True)
    monkeypatch.setenv('FACTORY_CC_FACTORY', 'true')
    result = request(failing, kind, PREFILL_CC)
    assert actions.poll_cc_requests(failing, 'rv') == []
    from jiuwenswarm.factory.taskgraph import operator_patch
    operator_patch(failing, 'rv', 'release', 'integrate', 'operator release')
    assert actions.poll_cc_requests(failing, 'rv') == []
    register(result['request_id'])
    assert actions.poll_cc_requests(failing, 'rv')[0]['request_id'] == result['request_id']


def test_deadline_pauses_a_held_request(failing, monkeypatch, contract_capsules):
    register = prefill_registration(failing, contract_capsules, existing=True)
    monkeypatch.setenv('FACTORY_CC_FACTORY', 'true')
    result = request(failing, 'fix', PREFILL_CC)
    pending, = actions.open_cc_requests(failing, 'rv')
    monkeypatch.setattr(actions.time, 'time', lambda: pending['at'] + 21601)
    assert actions.poll_cc_requests(failing, 'rv') == []
    reason = run_pause.current(failing, 'rv')['reason']
    assert 'deadline' in reason and PREFILL_CC in reason and result['request_id'] in reason
    hold = node(failing)['hold']
    assert hold.endswith(result['request_id'])
    expired, = records(failing, 'cc_request_expired')
    assert expired['request_id'] == result['request_id']
    register(result['request_id'])
    assert actions.poll_cc_requests(failing, 'rv') == []
    assert node(failing)['hold'] == hold
    assert run_pause.current(failing, 'rv')['reason'] == reason
    assert records(failing, 'cc_request_expired') == [expired]


@pytest.mark.parametrize(('command', 'detail'), [
    (f'{sys.executable} -c "import sys; sys.stderr.write(\'offline\'); sys.exit(17)"', 'offline'),
    ('/nonexistent/cc-factory', 'FileNotFoundError'), ('"bad command', 'ValueError')])
def test_failed_dispatch_records_error_and_pauses(failing, monkeypatch, command, detail):
    monkeypatch.setenv('FACTORY_CC_FACTORY', command)
    result = request(failing, 'fix', CC)
    dispatch, = records(failing, 'cc_request_dispatch')
    reason = run_pause.current(failing, 'rv')['reason']
    assert detail in json.dumps(dispatch) and detail in reason and result['request_id'] in reason
    assert node(failing)['hold'].endswith(result['request_id'])


@pytest.mark.parametrize('outcome', ['no_plan', 'error'])
def test_replan_failures_stay_open_and_can_be_retried(failing, monkeypatch, outcome):
    def planner(*args):
        if outcome == 'error':
            raise RuntimeError('planner offline')
        return None
    monkeypatch.setattr(actions, '_replanner', lambda: planner)
    result = actions.request_replan(failing, 'rv', 'integrate', 'split node', [fail(failing)])
    assert actions.run_replans(failing, 'rv')[0]['outcome'] == outcome
    req, = actions.open_replans(failing, 'rv')
    assert req['obs_id'] == result['request_id']
    pause = run_pause.current(failing, 'rv')['reason']
    assert req['obs_id'] in pause and ('planner offline' if outcome == 'error' else 'no plan') in pause
    assert not actions.run_replans(failing, 'rv')
    run_pause.resume(failing, 'rv', 'planner repaired')
    monkeypatch.setattr(actions, '_replanner', lambda: lambda *args: {'outcome': 'surfaced'})
    assert actions.run_replans(failing, 'rv')[0]['outcome'] == 'surfaced'
    assert not actions.open_replans(failing, 'rv')


def test_operator_replan_notes_append_once_per_request(failing, monkeypatch):
    monkeypatch.delenv('FACTORY_REPLANNER', raising=False)
    for reason in ['split node first', 'then replace node']:
        actions.request_replan(failing, 'rv', 'integrate', reason, [fail(failing)])
        actions.run_replans(failing, 'rv')
    notes = (failing.home / 'REPLAN.md').read_text()
    assert notes.count('split node first') == notes.count('then replace node') == 1
    assert len(actions.open_replans(failing, 'rv')) == 2


def test_check_errors_are_excluded_from_failure_streaks(failing):
    first = fail(failing)
    failing.append_observation('rv', dict(kind='node_check', host_run=dict(by='test'), values=dict(
        node_id='integrate', output='change', state='finished', passed=False, outcome='error')))

    def halts():
        return halt_policy.find(failing, 'rv', plan_get(failing, 'rv')['nodes'], failing.get_task('rv'))

    assert not halts()
    second = fail(failing)
    assert halts()[0]['evidence'] == [first, second]


def test_revised_settings_and_catalog_release_reach_normal_dispatch(store, tmp_path, monkeypatch):
    import yaml
    from scripts.factory import smoke_scheduler as smoke
    from jiuwenswarm.factory import final_binding, node_check, scheduler_brief

    root = smoke.make_ccs(tmp_path)
    locate = node_check.capsule_folder
    monkeypatch.setattr(node_check, 'capsule_folder', lambda cc, roots=None: locate(cc, roots or [root]))
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: root)
    capsule = smoke.THING_CC
    task, key = 'settings', 'integrate'
    smoke.new_task(store, tmp_path, task, smoke.preliminary_nodes())
    first = scheduler.finalize(store, task, key, smoke.good_final(), 'first settings')['digest']
    checkout = smoke.make_checkout(tmp_path / 'checkout')
    checks = node_check.NodeChecks(store, reviewer=smoke.Reviewer(fail_node=True), ccs_roots=[root])
    (checkout / 'a.c').write_text('int a = 1;\n')
    failed = smoke.pass_diff(checks, task, key, checkout)
    assert failed['outcome'] == 'fail' and failed['generation']['final'] == first
    old_release = final_binding.frozen_binding(store, task, key)['releases'][capsule]

    def tool_measurement():
        part = node_check.signoffs(store, task, node(store, key, task))[capsule]
        measurement, = part['measurements']
        return measurement

    failed_measurement = tool_measurement()
    path = root / 'thing' / 'cc.yaml'
    declaration = yaml.safe_load(path.read_text())
    declaration['version'] = '2.0.0'
    path.write_text(yaml.safe_dump(declaration))
    revised = smoke.revised_final()
    revised['node_limits']['turns'] = 10
    params = smoke.tool_inputs(revised)
    params['expect_range'] = [2, 200]
    weak = actions.revise_final(store, task, key, revised, 'widen verifier range')
    assert not weak['admitted'] and 'may only narrow' in ' '.join(weak['problems'])
    params['expect_range'] = [20, 80]
    second = actions.revise_final(store, task, key, revised, 'tighten range and turn limit')
    assert second['admitted'] and second['digest'] != first
    record = scheduler.recorded_finals(store, task)[-1]
    assert record['cc_versions'][capsule] == '2.0.0'
    checks.reviewer.fail_node = False
    passed = smoke.pass_diff(checks, task, key, checkout)
    binding = final_binding.frozen_binding(store, task, key)
    assert passed['outcome'] == 'pass' and passed['generation']['final'] == second['digest'] == binding['final_digest']
    passed_measurement = tool_measurement()
    assert passed_measurement['entry']['inputs'] == params
    assert passed_measurement['inputs_sha256'] != failed_measurement['inputs_sha256']
    assert final_binding.current_final(store, task, key)['final']['node_limits']['turns'] == 10
    assert binding['releases'][capsule]['version'] == '2.0.0'
    assert binding['releases'][capsule]['release'] != old_release['release']


def test_smoke_exercises_dispatch_and_each_adaptation(tmp_path, store):
    from scripts.factory import smoke_scheduler as smoke
    scenarios = (smoke.finalize_dispatch_pass, smoke.check_error_retry, smoke.operator_capsule_pause, smoke.fail_revise_pass)
    root = smoke.make_ccs(tmp_path)
    start = len(smoke.RESULTS)
    try:
        with smoke.scratch_env(tmp_path), pytest.MonkeyPatch.context() as patch:
            from jiuwenswarm.factory import node_check, scheduler_brief
            locate = node_check.capsule_folder
            patch.setattr(node_check, 'capsule_folder', lambda cc, roots=None: locate(cc, roots or [root]))
            patch.setattr(scheduler_brief, 'ccs_root', lambda: root)
            for scenario in scenarios:
                scenario(store, tmp_path, root)
        assert all(ok for _, ok in smoke.RESULTS[start:])
    finally:
        del smoke.RESULTS[start:]


def test_resolving_a_capsule_clears_the_stuck_revision(failing, monkeypatch, contract_capsules):
    register = prefill_registration(failing, contract_capsules, existing=True)
    monkeypatch.setenv('FACTORY_CC_FACTORY', 'true')
    check = fail(failing)
    state = {}
    c = Controller(store=failing, scheduler=lambda *args: 0)
    c._revise_failed('rv', state)
    assert state['parallel_stuck'] == {'integrate': 'tries'}
    result = actions.request_cc(failing, 'rv', 'integrate', dict(
        kind='fix', target={'cc': PREFILL_CC}, why='repair checker', evidence_ids=[check]))
    register(result['request_id'])
    _, resolved = c._scheduler_requests('rv', state)
    assert [r['request_id'] for r in resolved] == [result['request_id']]
    assert not state['parallel_stuck'] and not node(failing).get('final_contract')


def test_malformed_revision_cap_cannot_grant_extra_attempts():
    with pytest.raises(ValueError, match='max_node_attempts'):
        actions.max_attempts({'constraints': {'scheduler': {'max_node_attempts': 0}}})


def test_changed_preliminary_slot_reopens_finalize_tries(planned, tmp_path):
    from test_node_finalize import preliminary_nodes
    state = {}
    c = Controller(store=planned, scheduler=lambda *args: 0)
    assert c._finalize_pending('pf', state) == ['integrate']
    doc = preliminary_nodes()
    doc['nodes'][0]['slots'][1]['within'] = [0, 3]
    write_contract(tmp_path, doc)
    c._scheduler_requests('pf', state)
    assert not state['parallel_stuck'] and not state['finalize_tries']

    def admit(home, task, key, attempt, turn):
        assert attempt == 1
        assert scheduler.finalize(planned, task, key, good_final(doc['nodes'][0]), 'repaired slot', turn=turn)['admitted']
        return 0

    c.scheduler = admit
    assert c._finalize_pending('pf', state) == []
