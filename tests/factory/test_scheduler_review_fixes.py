"""Regression cases for interrupted and reopened scheduler work."""
import copy
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import cc_qualification, cc_selection, node_check, run_pause, scheduler
from jiuwenswarm.factory import scheduler_actions as actions
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.taskgraph import operator_patch, seed_plan

from test_cc_qualification import pair_v2
from test_cc_selection import CC as PROFILE_CC, SOURCE, UNIT
from test_node_check import git
from test_node_contracts import write_contract
from test_node_finalize import CC, good_final, planned
from test_node_kit_fixtures import RoleReviewer, check_diff, complete_diff
from test_scheduler_revise import fail, failing, node, revised_final


@pytest.fixture
def profile_task(store, tmp_path, request):
    max_attempts = getattr(request, 'param', 3)
    host = Host(store.home / 'ccstore')
    original = host.prepare(SOURCE)
    stable = host.release(original)[0]['version']
    prefix, patch = stable.rsplit('.', 1)

    # Seal alternate package bytes outside the catalog. Pin each policy at task creation.
    policies = []
    for revision in range(3):
        candidate = tmp_path / f'repair-{revision}'
        shutil.copytree(SOURCE, candidate)
        manifest = candidate / 'cc.yaml'
        declaration = yaml.safe_load(manifest.read_text())
        declaration['version'] = f'{prefix}.{int(patch) + revision}'
        if revision == 1:
            declaration['capabilities']['check_profile'] = copy.deepcopy(declaration['capabilities']['check'])
            roles_path = candidate / 'roles.json'
            roles = json.loads(roles_path.read_text())
            roles['capabilities']['check_profile'] = dict(roles['capabilities']['check'])
            roles_path.write_text(json.dumps(roles))
        manifest.write_text(yaml.safe_dump(declaration, sort_keys=False))
        (candidate / 'METHOD.md').write_text(f'Fixture repair {revision}: apply the explicit prefill setting.')
        policies.append(dict(id=f'repair-{revision}', release=host.prepare(candidate), capabilities=['apply'],
                             required_units=[UNIT], allowed_effects=['process.exec']))

    inspect = dict(node_id='integrate', kind='inspect', objective='Inspect the prefill setting', hands_to='deliver',
                   stage='preliminary', outputs=[dict(name='profile', kind='evidence',
                                                      criteria=['Only the chunk setting changes.'])],
                   ccs=[dict(cc=PROFILE_CC, outputs=['profile'], checker={'tools': []})],
                   verifier={'review': True})
    deliver = dict(node_id='deliver', kind='deliver', objective='Hand the candidate to the lab', hands_to='lab_manager',
                   predecessors=['integrate'], outputs=[dict(name='lab', kind='lab_request')],
                   ccs=[dict(cc='factory.lab_manager', outputs=['lab'], checker={'tools': []})],
                   verifier={'review': False})
    document = dict(format='factory.node-contracts/2', nodes=[inspect, deliver])
    store.create_task(dict(task_id='rv', objective=inspect['objective'], contract_id=write_contract(tmp_path, document),
                           allowed_effects=['process.exec'], constraints={
                               'scheduler': {'max_node_attempts': max_attempts},
                               'cc_qualification': {'policies': policies},
                           }))
    seed_plan(store, store.get_task('rv'))
    store.advance_decision('rv', 0, {'hypothesis': 'Vary only the prefill chunk'})
    final = draft_final(inspect)
    result = scheduler.finalize(store, 'rv', 'integrate', final, 'Bind the baseline capsule')
    assert result['admitted'], result
    return store, final, original, policies


def reject_profile(store):
    class RejectProfile(RoleReviewer):
        def __call__(self, prompt, *, role, workspace):
            if role == 'checker':
                return super().__call__(prompt, role=role, workspace=workspace)
            return json.dumps(dict(verdict='fail', outputs=[
                dict(output='profile', status='fail', evidence='Repair the candidate configuration')], issues=[]))

    report = store.append_observation('rv', dict(kind='profile_pair', values=pair_v2()))
    # Qualification requires the exact profile pair. The review cites the node's observation of that pair.
    observed = store.append_observation('rv', dict(kind='profile', values=dict(
        node_id='integrate', report_id=report['obs_id'], **report['values'])))
    candidates = {'profile': {'refs': {'evidence_ids': [observed['obs_id']]}}}
    checks = node_check.NodeChecks(store, reviewer=RejectProfile())
    signed = checks.start('rv', 'integrate', f'cc:{PROFILE_CC}', candidates=candidates,
                          step_claim='Inspect the candidate configuration', background=False)
    assert signed['passed'], signed
    failed = checks.start('rv', 'integrate', 'node', candidates=candidates, background=False)
    assert failed['outcome'] == 'fail', failed
    return failed['obs_id'], report['obs_id']


def request_repair(store):
    check_id, evidence_id = reject_profile(store)
    requested = actions.request_cc(store, 'rv', 'integrate', dict(
        kind='fix', target={'cc': PROFILE_CC}, why='repair the capsule', evidence_ids=[check_id]))
    assert requested['admitted'], requested
    return requested['request_id'], evidence_id


def register_repair(store, request_id, evidence_id, policy):
    verification = cc_qualification.verify_unit(store, 'rv', policy['release'], UNIT, evidence_id)
    return cc_selection.register(store, 'rv', request_id, policy['id'], [verification['observation_id']])


@pytest.mark.parametrize('profile_task', [2], indirect=True)
def test_capsule_repairs_consume_the_node_attempt_cap(profile_task, monkeypatch):
    store, final, prior_release, policies = profile_task
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    for generation in (2, 3):
        request_id, evidence_id = request_repair(store)
        request = store.read('rv', request_id)['values']
        assert request['target_release'] == prior_release
        assert request['target_version'] == Host(store.home / 'ccstore').release(prior_release)[0]['version']
        if generation == 3:
            with pytest.raises(ValueError, match='requires a new version and release'):
                register_repair(store, request_id, evidence_id, policies[1])
        selected = register_repair(store, request_id, evidence_id, policies[generation - 1])
        resolved, = actions.poll_cc_requests(store, 'rv')
        assert (resolved['request_id'], resolved['selected']['release']) == (request_id, selected['release'])
        run_pause.resume(store, 'rv', 'Continue with the qualified repair')
        prior_release = selected['release']
        proposal = dict(final, outputs=[dict(final['outputs'][0], criteria=[
            *final['outputs'][0]['criteria'], f'Inspect the configuration for repair {generation}.'])])
        result = scheduler.finalize(store, 'rv', 'integrate', proposal, 'Use the repair')
        if generation == 2:
            assert result['admitted'], result
            assert actions.attempts_used(store, 'rv', 'integrate') == 2
            assert scheduler.bind_dispatch(store, 'rv', node(store))['releases'][PROFILE_CC]['release'] == selected['release']
        else:
            assert not result['admitted'] and result['outcome'] == 'owner_decision_needed'
            assert any('has used its 2 attempts' in problem for problem in result['problems'])
    assert len(scheduler.recorded_finals(store, 'rv')) == 2


def test_only_a_qualified_new_version_can_refinalize_an_unchanged_contract(profile_task, monkeypatch):
    store, final, original, policies = profile_task
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    request_id, evidence_id = request_repair(store)
    assert policies[0]['release'] != original
    with pytest.raises(ValueError, match='requires a new version and release'):
        register_repair(store, request_id, evidence_id, policies[0])
    assert not actions.poll_cc_requests(store, 'rv')
    assert node(store)['hold'] == actions.AWAITING_CC + request_id

    registered = register_repair(store, request_id, evidence_id, policies[1])
    resolved, = actions.poll_cc_requests(store, 'rv')
    assert resolved['selected']['registration'] == registered['registration']
    run_pause.resume(store, 'rv', 'Continue with the qualified repair')
    result = scheduler.finalize(store, 'rv', 'integrate', final, 'Use repaired capsule')
    assert result['admitted'], result
    assert scheduler.bind_dispatch(store, 'rv', node(store))['releases'][PROFILE_CC]['release'] == registered['release']
    reject_profile(store)
    repeated = actions.revise_final(store, 'rv', 'integrate', final, 'Identical attempt')
    assert not repeated['admitted'] and any('repeats a final' in p for p in repeated['problems'])


def test_new_checker_is_qualified_only_for_the_reopened_dispatch(profile_task, monkeypatch):
    from jiuwenswarm.factory.node_contract import dispatched_catalog
    from jiuwenswarm.factory.node_finalize import shape_problems
    store, final, original, policies = profile_task
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    request_id, evidence_id = request_repair(store)
    selected = register_repair(store, request_id, evidence_id, policies[1])
    actions.poll_cc_requests(store, 'rv')
    run_pause.resume(store, 'rv', 'Use the selected release')
    final['ccs'][0]['checker']['tools'].append(dict(tool=PROFILE_CC + '.check_profile', outputs=['profile']))
    with dispatched_catalog(store, 'rv'):
        assert any('checker-only' in issue for issue in shape_problems(final))
    preview = scheduler.preview_proposal(store, 'rv', 'integrate', final, 'Use new checker')
    assert preview['validated'], preview
    result = scheduler.finalize(store, 'rv', 'integrate', final, 'Use new checker')
    assert result['admitted'], result
    assert scheduler.bind_dispatch(store, 'rv', node(store))['releases'][PROFILE_CC]['release'] == selected['release']
    assert 'check_profile' not in Host(store.home / 'ccstore').release(original)[0]['capabilities']


def diff_candidate(tmp_path):
    repo = tmp_path / 'checkout'
    repo.mkdir()
    git(repo, 'init', '-q')
    git(repo, 'commit', '--allow-empty', '-qm', 'fixture base')
    (repo / 'a.c').write_text('int a = 1;\n')
    return repo


def test_replacement_pass_clears_give_up(failing, tmp_path):
    controller = Controller(store=failing, scheduler=lambda *args: 0)
    state = {}
    check = fail(failing)
    controller._revise_failed('rv', state)
    assert state['scheduler_stuck_at']['integrate']['check_id'] == check
    checks = node_check.NodeChecks(failing, reviewer=RoleReviewer())
    _, replacement = complete_diff(checks, 'rv', diff_candidate(tmp_path))
    assert replacement['passed'] and replacement['generation'] == failing.read('rv', check)['values']['generation']
    controller._scheduler_requests('rv', state)
    assert not state['parallel_stuck'] and not state['revise_tries']


def test_merge_reopen_count_reaches_revise_brief(failing):
    check = fail(failing)
    scheduler.host_record(failing, 'rv', actions.MERGE_REOPEN_KIND, dict(node_id='integrate', predecessor='other',
                          conflict=check), by='scheduler', module=actions.MODULE, limitations='recorded reopen')
    failure = scheduler.finalize_brief(failing, 'rv', 'integrate')['failure']
    assert failure['attempts_used'] == actions.failures(failing, 'rv')[0]['attempts'] == 2


def test_superseded_generation_error_is_recorded_as_stale(failing, tmp_path, monkeypatch):
    checks = node_check.NodeChecks(failing, reviewer=RoleReviewer())
    monkeypatch.setattr(node_check, '_spawn', lambda *args, **kwargs: None)
    queued = check_diff(checks, 'rv', diff_candidate(tmp_path), background=True)
    operator_patch(failing, 'rv', 'reopen', 'integrate', 'Replace first final')
    result = scheduler.finalize(failing, 'rv', 'integrate', revised_final(), 'Next final')
    assert result['admitted'], result
    packet = json.loads((checks._root() / queued['check_id'] / 'request.json').read_text())
    late = checks._decide(packet)
    assert late['outcome'] == 'error' and not node_check.signoffs(failing, 'rv', node(failing))
    for _ in range(2):
        assert actions.retry_check_errors(failing, 'rv') == (set(), set())
    stale, = scheduler._host_records(failing, 'rv', 'scheduler_check_stale')
    assert stale[1]['check_id'] == late['obs_id'] and stale[1]['request_seq'] == queued['request_seq']


@pytest.mark.parametrize('worker_files', ['abandoned', 'missing'])
def test_lost_retry_is_charged_until_pause(failing, tmp_path, monkeypatch, worker_files):
    script = tmp_path / 'offline.py'
    script.write_text('raise SystemExit("reviewer unavailable")')
    monkeypatch.setenv('FACTORY_REVIEW_CMD', f'{sys.executable} {script}')
    monkeypatch.setenv('FACTORY_REVIEW_TIMEOUT', '1')
    candidates = {'change': {'checkout': str(diff_candidate(tmp_path))}}
    signed = node_check.NodeChecks(failing, reviewer=RoleReviewer()).start(
        'rv', 'integrate', f'cc:{CC}', candidates=candidates, step_claim='Check the candidate diff', background=False)
    assert signed['passed'], signed
    checks = node_check.NodeChecks(failing)
    error = checks.start('rv', 'integrate', 'node', candidates=candidates, background=False)
    assert error['outcome'] == 'error' and 'reviewer unavailable' in error['reason']

    pending = []
    monkeypatch.setattr(node_check, '_spawn', lambda argv, **kwargs: pending.append(Path(argv[-1])))
    clock = SimpleNamespace(time=time.time)
    monkeypatch.setattr(actions, 'time', clock)
    for retry in range(1, actions.ERROR_RETRIES + 1):
        clock.time = time.time
        assert actions.retry_check_errors(failing, 'rv') == ({'integrate'}, set())
        assert len(pending) == retry
        assert (pending[-1] / 'request.json').is_file()
        if worker_files == 'missing':
            shutil.rmtree(pending[-1])
        assert actions.retry_check_errors(failing, 'rv') == ({'integrate'}, set())
        assert len(pending) == retry
        assert not run_pause.current(failing, 'rv')
        clock.time = lambda: time.time() + 1800
        actions.retry_check_errors(failing, 'rv')
    pause = run_pause.current(failing, 'rv')
    assert pause and 'did not report before its deadline' in pause['reason']
    actions.retry_check_errors(failing, 'rv')
    assert run_pause.current(failing, 'rv')['obs_id'] == pause['obs_id']
    assert len(pending) == actions.ERROR_RETRIES
    finished = [c for c in node_check.checks_for(failing, 'rv', 'integrate', 'node') if c['state'] == 'finished']
    assert [c['request_seq'] for c in finished] == [1, 2, 3]
    assert all(c['outcome'] == 'error' and c['key'] == error['key'] for c in finished)


@pytest.mark.parametrize('with_probes', [False, True])
def test_decision_retry_preserves_reserved_runtime_evidence(with_probes):
    packet = {field: None for field in actions.DECISION_PACKET_FIELDS}
    packet['request_seq'] = 3
    if with_probes:
        packet['runtime_probe_ids'] = ['exact-runtime-probe']
    result = dict(packet, runtime_probes=[{'expanded': True}], outcome='error')
    retry = actions._decision_retry_packet(result)
    assert retry == packet
    assert node_check._packet_digest(retry) == node_check._packet_digest(packet)


def test_host_error_pause_survives_interruption(planned, monkeypatch):
    turn = scheduler.issue_turn(planned, 'pf', 'integrate', 1, deadline_s=60)

    def crash(*args, **kwargs):
        raise RuntimeError('injected interruption')

    monkeypatch.setattr(scheduler, 'proposal_problems', crash)
    refused = scheduler.finalize(planned, 'pf', 'integrate', good_final(), 'first', turn=turn['token'])
    assert refused['outcome'] == 'host_error'
    with monkeypatch.context() as patch:
        patch.setattr(run_pause, 'pause', crash)
        with pytest.raises(RuntimeError, match='interruption'):
            scheduler.close_turn(planned, 'pf', turn['turn_id'], 0)
    scheduler.reconcile_turns(planned, 'pf')
    assert run_pause.current(planned, 'pf')['reason'].startswith('Host validation failed')
    run_pause.resume(planned, 'pf', 'validation repaired')
    scheduler.reconcile_turns(planned, 'pf')
    assert run_pause.current(planned, 'pf') is None


def test_operator_can_cancel_capability_only_request(profile_task):
    store, _, _, _ = profile_task
    req = scheduler.host_record(store, 'rv', actions.CC_REQUEST_KIND, dict(
        node_id='integrate', kind='new', target=None, capability='historical', at=time.time()),
        by='scheduler', module=actions.MODULE, limitations='historical request')
    operator_patch(store, 'rv', 'hold', 'integrate', actions.AWAITING_CC + req['obs_id'])
    actions.poll_cc_requests(store, 'rv')
    assert run_pause.current(store, 'rv')
    cmd = [sys.executable, '-m', actions.__name__, 'cancel-cc-request', 'rv', req['obs_id'],
           'capability no longer required', '--home', str(store.home)]
    cancelled = json.loads(subprocess.check_output(cmd, text=True))
    assert cancelled['how'] == 'cancelled'
    run_pause.resume(store, 'rv', 'continue')
    assert not actions.poll_cc_requests(store, 'rv') and not actions.open_cc_requests(store, 'rv')
    assert not node(store).get('hold') and not run_pause.current(store, 'rv')
    resolved, = scheduler._host_records(store, 'rv', actions.CC_RESOLVED_KIND)
    assert resolved[1]['request_id'] == req['obs_id'] and resolved[1]['by'] == 'operator'
