"""Exercise the RSI CLI, Scheduler admission, Factory qualification and consumer together."""
import copy
import hashlib
import json
import os
from pathlib import Path
import runpy
import shutil
import subprocess
import sys
import time

import pytest

from jiuwenswarm.ccv2.ccv2 import Host
from jiuwenswarm.factory import api, cc_factory, cc_selection, node_contract, rsi_cc_requests, scheduler, scheduler_actions
from jiuwenswarm.factory import cc_proposal_intake
from jiuwenswarm.factory.node_finalize import draft_final
from jiuwenswarm.factory.node_worker import actor_catalog
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import plan_get, seed_plan
from test_cc_exact_patch import CC as PATCH_CC, _bundle, _patch
from test_cc_factory import ARGUMENT, CC, TARGET, case, intake, request, role_runner
from test_cc_selection import SOURCE

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = Path(os.environ.get('RSI_CC_TEST_PACKAGE', ROOT / 'packages/software-factory-rsi'))
TRACE = runpy.run_path(str(PACKAGE / 'integrations/m2/trace.py'))


def node(*args):
    return subprocess.check_output(['node', *map(str, args)], cwd=PACKAGE, text=True).strip()


def rsi_finding(workspace):
    node('rsi/cli/index.js', 'init', '--workspace', workspace, '--factory', ROOT)
    return json.loads(node('--input-type=module', '-e', """
        import {Store} from './rsi/store/index.js';
        import {createRecord} from './rsi/records/index.js';
        const store = new Store(process.argv[1]);
        const {factoryId} = store.events().find(e=>e.type==='workspace_config').payload;
        const ref = store.put(createRecord({factory_id:factoryId, kind:'artifact',
          producer:{role:'orchestrator', skills:[], models:[]},
          payload:{artifact_type:'rsi_diagnosis_advisory', content:{finding:'Check negative token reservations'}}}));
        console.log(JSON.stringify(ref));
        store.close();
    """, workspace))


def contract_file(tmp_path):
    doc = json.loads((SOURCE.parents[1] / 'contracts/star-deepseek-v2.json').read_text())
    inspect = dict(node_id='inspect', kind='inspect', objective='Check token reservations', hands_to='deliver',
        stage='preliminary', outputs=[dict(name='result', kind='evidence', criteria=['Correct token count'])],
        ccs=[], slots=[dict(id='bind', at='ccs', kind='ccs', **{'from': 'catalog'})], verifier={'review': True})
    deliver = dict(node_id='deliver', kind='deliver', objective='Send results', hands_to='lab_manager',
        predecessors=['inspect'], outputs=[dict(name='lab', kind='lab_request')],
        ccs=[dict(cc='factory.lab_manager', outputs=['lab'], checker={'tools': []})], verifier={'review': False})
    doc['extensions'][node_contract.EXTENSION] = dict(format='factory.node-contracts/2', nodes=[inspect, deliver])
    path = tmp_path / 'contract.json'
    path.write_text(json.dumps(doc))
    return path


@pytest.mark.parametrize(('override', 'message'), [
    ({'target': 'outside.map'}, 'component map'),
    ({'operation': 'different'}, 'verified RSI operation'),
    ({'reference_program': {'value': -1}}, 'did not reproduce'),
])
def test_generated_intake_must_match_the_request_and_reproduce_its_cases(override, message):
    proposal = dict(cc='fixture.proposed_count', rsi_resolution_operation='count', capability='Return a count')
    target = dict(target=TARGET, operation='count', description='Return tokens', preserves='Integer count',
                  stock_fixture='Object with tokens field', reference_program={'get': ['tokens']},
                  training=[case('a', 'count', 1, 1), case('b', 'count', 2, 2)],
                  held_out=[case('c', 'count', 3, 3), case('d', 'count', 4, 4)])
    with pytest.raises(ValueError, match=message):
        cc_proposal_intake._target({**target, **override}, proposal, [TARGET])


def test_admitted_proposal_creates_and_qualifies_one_operation_without_intake(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    name, op = 'fixture.proposed_count', 'count'
    with Store(tmp_path / 'factory') as store:
        store.create_task(dict(task_id='task', objective='Report a nonnegative count',
            contract_id=str(contract_file(tmp_path)), constraints={'cc_factory': {'component_map': [TARGET]}},
            allowed_effects=['process.exec']))
        seed_plan(store, store.get_task('task'))
        observation = store.append_observation('task', dict(kind='count', values={'tokens': -1}))
        proposal = dict(mode='new', cc=name, why='Preserve nonnegative counts', capability='Clamp count at zero',
            finding_id=observation['obs_id'], rsi_finding_ref={'id': 'finding/count', 'sha256': 'a' * 64})
        rsi_cc_requests.submit(store, 'task', 'inspect', proposal)
        hint, = rsi_cc_requests.pending(store, 'task', 'inspect')
        turn = scheduler.issue_turn(store, 'task', 'inspect', 1, deadline_s=120)
        monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
        sent = api.dispatch(store, 'task', 'scheduler.cc_request',
                            {'inputs': dict(node_id='inspect', **hint['request'])})['result']
        assert sent['admitted'] and not sent['sent'].get('forward_pending')
        calls = []
        expression = {'max': [{'get': ['tokens']}, {'value': 0}]}

        async def runner(role, session_id, payload, timeout):
            calls.append(role)
            if role == 'intake_author':
                assert payload['requirements']['finding_id'] == observation['obs_id']
                if 'validation_error' not in payload:
                    return {'description': 'incomplete draft'}
                return dict(target=TARGET, operation=op, description='Clamp tokens at zero', preserves=['Positive counts'],
                    stock_fixture={'argument': {'tokens': 'integer'}, 'result': 'integer'}, reference_program=expression,
                    training=[case('negative', op, -1, 0), case('positive', op, 3, 3)],
                    held_out=[case('other', op, -4, 0), case('zero', op, 0, 0)])
            assert 'held_out' not in payload
            if role == 'checker_author':
                return await role_runner()(role, session_id, payload, timeout)
            if role == 'actor_author':
                return dict(skill='Return the greater of tokens and zero.', operations={op: 'Clamp tokens at zero'},
                            tools={op: expression})
            return dict(programs={op: expression})

        rid = sent['request_id']
        for _ in range(2):
            result = cc_proposal_intake.run(store, 'task', rid, runner=runner)
            assert result['outcome'] == 'experimental_admitted', result
        assert calls == ['intake_author', 'intake_author', 'checker_author', 'actor_author', 'qualifier']
        selection = cc_selection.resolve(store, 'task', rid)
        assert selection['qualification']['primary_operation'] == op
        assert scheduler_actions.poll_cc_requests(store, 'task')
        binding = scheduler_actions.selected_capsules(store, 'task', 'inspect')[name]
        host = Host(store.home / 'ccstore', session_grants=['process.exec'])
        actual = host.call(binding['release'], op, {'argument': {'tokens': -7}}, grants=['process.exec'])
        assert actual['outputs'] == {'result': 0}
        trace = TRACE['trace_run'](store.home, TRACE['factory_run_id'](str(store.home), 'task'), str(store.home), True)
        assert any(row['registration']['values']['cc'] == name for row in trace['cc_requests'])


@pytest.mark.parametrize('mode', ['new', 'indirect', 'direct'])
def test_rsi_cli_to_selected_operation(intake, tmp_path, monkeypatch, mode):
    if not shutil.which('node') or int(node('--version').lstrip('v').split('.')[0]) < 24:
        pytest.skip('RSI CLI requires Node 24')
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    workspace, home = tmp_path / 'controller', tmp_path / 'factory'
    finding = rsi_finding(workspace)
    spec = copy.deepcopy(intake)
    target = spec['targets'][0]
    cc = PATCH_CC if mode == 'direct' else CC
    options = dict(component_map=[TARGET], max_seconds=120)
    with Store(home) as store:
        host = Host(home / 'ccstore', session_grants=['process.exec'])
        parent = None
        extra = []
        if mode == 'direct':
            bundle = tmp_path / 'existing'
            image = os.environ.get('FACTORY_CC_PATCH_TEST_IMAGE')
            _bundle(bundle, image)
            parent = host.prepare(bundle)
            options['patch_profiles'] = {'reserve': dict(cc=cc, parent_release=parent, operation='reserve',
                route='ccv2-image' if image else 'ccv2-fixture',
                regression=dict(inputs={'argument': -1}, parent_outputs={'result': -1}, expected_outputs={'result': 0}),
                happy=dict(inputs={'argument': 3}, expected_outputs={'result': 3}))}
            patch = tmp_path / 'repair.diff'
            patch.write_bytes(_patch(bundle, image=bool(image)))
            extra = ['--patch', patch]
        else:
            if mode == 'indirect':
                target.update(version='1.0.1', defect_case='negative')
                target['held_out'].append(case('negative', 'reserve', -2, 0))
            entry = tmp_path / 'intake.json'
            entry.write_bytes(json.dumps(spec).encode())
            options['request_intakes'] = {cc: dict(path=str(entry), sha256=hashlib.sha256(entry.read_bytes()).hexdigest())}
        store.create_task(dict(task_id='task', objective='Verify an RSI capsule change',
            contract_id=str(contract_file(tmp_path)), constraints={'cc_factory': options}, allowed_effects=['process.exec']))
        seed_plan(store, store.get_task('task'))
        if mode == 'indirect':
            original = cc_factory.run(store, 'task', intake, request(store), runner=role_runner(reserve=ARGUMENT))
            parent = original['candidates'][0]['release']
            bundle = host.release(parent)[1]
        if mode == 'indirect':
            catalog = scheduler.catalog()
            catalog[cc] = dict(version='1.0.0', folder=str(bundle))
            monkeypatch.setattr(scheduler, 'catalog', lambda: catalog)
        evidence = store.append_observation('task', dict(kind='reservation_example', values={'tokens': -1}))
        proposal = dict(mode=mode, cc=cc, finding_ref=finding, finding_id=evidence['obs_id'],
                        why='Handle negative token reservations', capability='reserve')
        if mode == 'direct':
            proposal['parent_release'] = parent
            proposal['check_profile'] = 'reserve'
        path = tmp_path / 'proposal.json'
        path.write_text(json.dumps(proposal))
        args = ['rsi/cli/index.js', 'cc-request', '--workspace', workspace, '--factory-checkout', ROOT, '--home', home,
                '--task', 'task', '--node', 'inspect', '--proposal', path, '--python', sys.executable, *extra]
        submission = json.loads(node(*args))
        assert json.loads(node(*args))['proposal_id'] == submission['proposal_id']
        hint, = rsi_cc_requests.pending(store, 'task', 'inspect')
        assert hint['request']['evidence_ids'] == [submission['proposal_id']]
        turn = scheduler.issue_turn(store, 'task', 'inspect', 1, deadline_s=120)
        monkeypatch.setenv('FACTORY_AGENT_ROLE', 'scheduler')
        monkeypatch.setenv('FACTORY_SCHEDULER_TURN', turn['token'])
        sent = api.dispatch(store, 'task', 'scheduler.cc_request',
                            {'inputs': dict(node_id='inspect', **hint['request'])})['result']
        assert sent['admitted'], sent
        if mode == 'indirect':
            packet = dict(proposal=submission['proposal_id'], route=dict(home=str(home), task_id='task',
                          node_id='inspect', finding_id=evidence['obs_id']))
            reader = PACKAGE / 'operations/repair_receipts.py'
            rows = json.loads(subprocess.check_output([sys.executable, str(reader)], input=json.dumps(packet), text=True))
            assert dict(kind='scheduler_parent', ref=sent['request_id'], parent_release=parent) in rows
        if mode != 'direct':
            # Only the generative roles are deterministic test substitutes.
            run = cc_factory.run
            monkeypatch.setattr(cc_factory, 'run', lambda store, task, spec, ref:
                                run(store, task, spec, ref, runner=role_runner()))
        until = time.monotonic() + 125
        while time.monotonic() < until:
            resolved = scheduler_actions.poll_cc_requests(store, 'task')
            if any(row['request_id'] == sent['request_id'] for row in resolved):
                break
            result = cc_factory.result(store, 'task', request_id=sent['request_id'])
            if result and result['outcome'] != 'experimental_admitted':
                pytest.fail(str(result))
            time.sleep(0.1)
        else:
            pytest.fail(f'Scheduler did not resolve the {mode} request')
        child = cc_selection.resolve(store, 'task', sent['request_id'])
        assert child and child['release'] != parent
        binding = scheduler_actions.selected_capsules(store, 'task', 'inspect')[cc]
        assert binding['release'] == child['release'] and 'reserve' in binding['capabilities']
        arg = -3 if mode == 'direct' else {'tokens': -3}
        task = store.get_task('task')
        current = next(n for n in plan_get(store, 'task')['nodes'] if n['node_id'] == 'inspect')
        final = draft_final(scheduler.preliminary_for(task, current, node_contract.for_task(task)))
        final['ccs'] = [dict(cc=cc, outputs=['result'], checker={'tools': []})]
        final['work'] = {'capability': cc + '.reserve'}
        admitted = scheduler.finalize(store, 'task', 'inspect', final, 'Run the qualified reserve operation')
        assert admitted['admitted'], admitted
        current = next(n for n in plan_get(store, 'task')['nodes'] if n['node_id'] == 'inspect')
        dispatch = scheduler.bind_dispatch(store, 'task', current)
        assert dispatch['releases'][cc]['release'] == child['release']
        actor = actor_catalog([SOURCE.parent], home / 'ccstore', ['process.exec'], tmp_path, home, 'task', 'inspect')
        actual = actor.host.call(actor.release_for(cc), 'reserve', {'argument': arg}, grants=['process.exec'])
        assert actual['state'] == 'succeeded' and actual['outputs'] == {'result': 0}, actual
        trace = TRACE['trace_run'](home, TRACE['factory_run_id'](str(home), 'task'), str(home), True)
        chosen = next(row for row in trace['cc_requests'] if row['request_id'] == sent['request_id'])
        assert chosen['registration']['values']['release'] == child['release']
        assert chosen['rsi_proposal']['observation_id'] == submission['proposal_id']
        assert chosen['rsi_proposal']['values']['rsi_finding_ref'] == finding
        if mode == 'direct':
            proof, = trace['qualification_receipts']
            assert proof['values']['source']['patch_sha256'] == hashlib.sha256(patch.read_bytes()).hexdigest()
            assert set(proof['values']['calls']) == {'parent_regression', 'child_regression', 'child_happy'}
        print(json.dumps(dict(mode=mode, proposal=submission['proposal_id'], parent=parent,
                              release=child['release'], call=actual['key'], output=actual['outputs'])))
