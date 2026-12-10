"""Exercise the RSI CLI, Scheduler admission, Factory qualification and consumer together."""
import copy
import difflib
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
from jiuwenswarm.factory import cc_proposal_intake, rsi_cc_lookup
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


def rsi_finding(workspace, description):
    node('rsi/cli/index.js', 'init', '--workspace', workspace, '--factory', ROOT)
    return json.loads(node('--input-type=module', '-e', """
        import {Store} from './rsi/store/index.js';
        import {createRecord} from './rsi/records/index.js';
        const store = new Store(process.argv[1]);
        const {factoryId} = store.events().find(e=>e.type==='workspace_config').payload;
        const ref = store.put(createRecord({factory_id:factoryId, kind:'artifact',
          producer:{role:'orchestrator', skills:[], models:[]},
          payload:{artifact_type:'rsi_diagnosis_advisory', content:{finding:process.argv[2]}}}));
        console.log(JSON.stringify(ref));
        store.close();
    """, workspace, description))


def contract_file(tmp_path, objective='Check token reservations'):
    doc = json.loads((SOURCE.parents[1] / 'contracts/star-deepseek-v2.json').read_text())
    inspect = dict(node_id='inspect', kind='inspect', objective=objective, hands_to='deliver',
        stage='preliminary', outputs=[dict(name='result', kind='evidence', criteria=[objective])],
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


def precision_outputs(error, equal):
    return {'result': dict(max_abs_error=error, rmse=float(error), within_budget=error == 0,
                           exact_equal=equal, exact_gate=equal, numerical_change=not equal,
                           approximation_gate=error == 0, qualification='cpu_reference_qualified',
                           model_quality_proven=False)}


def precision_inputs(reference, candidate):
    return {'request': {'reference': [reference], 'candidate': [candidate]}}


def precision_patch(bundle):
    # The shipped implementation rounds the integer to binary64 before subtracting.
    replacements = {
        'cc.yaml': [('version: 1.0.3', 'version: 1.0.4')],
        'components/precision.py': [
            ('import math', 'from fractions import Fraction\nimport math'),
            ('abs(a-b) for a,b in zip(reference,candidate)',
             'abs(a-b) if type(a) is type(b) else float(abs(Fraction(a)-Fraction(b)))\n'
             '              for a,b in zip(reference,candidate)')],
    }
    patch = []
    for name, edits in replacements.items():
        original = (bundle / name).read_text(encoding='utf-8')
        updated = original
        for before, after in edits:
            assert updated.count(before) == 1
            updated = updated.replace(before, after)
        patch.extend(difflib.unified_diff(original.splitlines(True), updated.splitlines(True),
                                          fromfile='a/' + name, tofile='b/' + name))
    return ''.join(patch).encode()


@pytest.mark.parametrize('scenario', ['new', 'indirect', 'direct',
    pytest.param('native', marks=pytest.mark.skipif(not os.environ.get('FACTORY_CC_PATCH_TEST_IMAGE'),
        reason='Set FACTORY_CC_PATCH_TEST_IMAGE to a local digest-pinned Python image'))])
def test_rsi_cli_to_selected_operation(intake, tmp_path, monkeypatch, scenario):
    if not shutil.which('node') or int(node('--version').lstrip('v').split('.')[0]) < 24:
        pytest.skip('RSI CLI requires Node 24')
    monkeypatch.delenv('FACTORY_CC_FACTORY', raising=False)
    workspace, home = tmp_path / 'controller', tmp_path / 'factory'
    native = scenario == 'native'
    mode = 'direct' if native else scenario
    why = 'Measure the full error for mixed integer and floating-point tensors' if native else 'Handle negative token reservations'
    finding = rsi_finding(workspace, why)
    spec = copy.deepcopy(intake)
    target = spec['targets'][0]
    cc = 'engine.precision_lab' if native else PATCH_CC if mode == 'direct' else CC
    operation = 'evaluate' if native else 'reserve'
    actor_inputs = precision_inputs(2**53 + 3, float(2**53 + 4)) if native else {
        'argument': -3 if mode == 'direct' else {'tokens': -3}}
    expected = precision_outputs(1.0, False) if native else {'result': 0}
    options = dict(component_map=[TARGET], max_seconds=120)
    with Store(home) as store:
        host = Host(home / 'ccstore', session_grants=['process.exec'])
        parent = None
        extra = []
        if mode == 'direct':
            image = os.environ.get('FACTORY_CC_PATCH_TEST_IMAGE')
            if native:
                bundle = ROOT / 'jiuwenswarm/factory/ccs/precision_lab'
                profile = dict(route='ccv2-native-image', runner_image=image,
                    regression=dict(inputs=precision_inputs(2**53 + 1, float(2**53)),
                                    parent_outputs=precision_outputs(0.0, False), expected_outputs=expected),
                    happy=dict(inputs=precision_inputs(3, 3), expected_outputs=precision_outputs(0, True)))
                patch_bytes = precision_patch(bundle)
            else:
                bundle = tmp_path / 'existing'
                _bundle(bundle, image)
                profile = dict(route='ccv2-image' if image else 'ccv2-fixture',
                    regression=dict(inputs={'argument': -1}, parent_outputs={'result': -1}, expected_outputs={'result': 0}),
                    happy=dict(inputs={'argument': 3}, expected_outputs={'result': 3}))
                patch_bytes = _patch(bundle, image=bool(image))
            parent = host.prepare(bundle)
            options['patch_profiles'] = {operation: dict(cc=cc, parent_release=parent, operation=operation, **profile)}
            patch = tmp_path / 'repair.diff'
            patch.write_bytes(patch_bytes)
            extra = ['--patch', patch]
        else:
            if mode == 'indirect':
                target.update(version='1.0.1', defect_case='negative')
                target['held_out'].append(case('negative', 'reserve', -2, 0))
            entry = tmp_path / 'intake.json'
            entry.write_bytes(json.dumps(spec).encode())
            options['request_intakes'] = {cc: dict(path=str(entry), sha256=hashlib.sha256(entry.read_bytes()).hexdigest())}
        store.create_task(dict(task_id='task', objective='Verify an RSI capsule change',
            contract_id=str(contract_file(tmp_path, why)), constraints={'cc_factory': options}, allowed_effects=['process.exec']))
        seed_plan(store, store.get_task('task'))
        if mode == 'indirect':
            original = cc_factory.run(store, 'task', intake, request(store), runner=role_runner(reserve=ARGUMENT))
            parent = original['candidates'][0]['release']
            bundle = host.release(parent)[1]
        if mode == 'indirect':
            catalog = scheduler.catalog()
            catalog[cc] = dict(version='1.0.0', folder=str(bundle))
            monkeypatch.setattr(scheduler, 'catalog', lambda: catalog)
        evidence = store.append_observation('task', dict(kind='operation_example',
            values=profile['regression'] if native else {'tokens': -1}))
        proposal = dict(mode=mode, cc=cc, finding_ref=finding, finding_id=evidence['obs_id'],
                        why=why, capability=operation)
        if mode == 'direct':
            proposal['parent_release'] = parent
            proposal['check_profile'] = operation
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
        assert binding['release'] == child['release'] and operation in binding['capabilities']
        task = store.get_task('task')
        current = next(n for n in plan_get(store, 'task')['nodes'] if n['node_id'] == 'inspect')
        final = draft_final(scheduler.preliminary_for(task, current, node_contract.for_task(task)))
        final['ccs'] = [dict(cc=cc, outputs=['result'], checker={'tools': []})]
        final['work'] = {'capability': cc + '.' + operation}
        admitted = scheduler.finalize(store, 'task', 'inspect', final, 'Run the qualified ' + operation + ' operation')
        assert admitted['admitted'], admitted
        current = next(n for n in plan_get(store, 'task')['nodes'] if n['node_id'] == 'inspect')
        dispatch = scheduler.bind_dispatch(store, 'task', current)
        assert dispatch['releases'][cc]['release'] == child['release']
        actor = actor_catalog([SOURCE.parent], home / 'ccstore', ['process.exec'], tmp_path, home, 'task', 'inspect')
        actual = actor.host.call(actor.release_for(cc), operation, actor_inputs, grants=['process.exec'])
        assert actual['state'] == 'succeeded' and actual['outputs'] == expected, actual
        trace = TRACE['trace_run'](home, TRACE['factory_run_id'](str(home), 'task'), str(home), True)
        chosen = next(row for row in trace['cc_requests'] if row['request_id'] == sent['request_id'])
        assert chosen['registration']['values']['release'] == child['release']
        assert chosen['rsi_proposal']['observation_id'] == submission['proposal_id']
        assert chosen['rsi_proposal']['values']['rsi_finding_ref'] == finding
        if mode == 'direct':
            proof, = trace['qualification_receipts']
            assert proof['values']['source']['patch_sha256'] == hashlib.sha256(patch.read_bytes()).hexdigest()
            assert set(proof['values']['calls']) == {'parent_regression', 'child_regression', 'child_happy'}
        report = dict(mode=mode, cc=cc, proposal=submission['proposal_id'], request=sent['request_id'],
                      registration=chosen['registration']['observation_id'], parent=parent,
                      release=child['release'], call=actual['key'], output=actual['outputs'])
        if native:
            before, after = host.release(parent)[0], host.release(child['release'])[0]
            assert proof['release']['manifest']['native_runner'] == {'operation': operation, 'image': image}
            with Store.open_readonly(home) as reader:
                inventory = rsi_cc_lookup.lookup(reader, 'task', 'inspect', evidence['obs_id'], {'cc': cc})
            pinned, = inventory['candidates']
            assert pinned['source'] == 'node_final' and pinned['release'] == child['release']
            assert before['id'] == after['id'] == cc
            assert (before['version'], after['version']) == ('1.0.3', '1.0.4')
            assert before['bindings'] == after['bindings']
            assert after['bindings'][after['capabilities'][operation]['using']]['kind'] == 'native'
            assert actual['release'] == child['release'] and actual['capability'] == operation
            assert actual['provenance']['native_runner_image'] == image
            assert actual['effects']['assurance'] == 'container' and 'network_disabled' in actual['effects']['enforced']
            value = proof['values']
            assert (value['route'], value['native_runner_image']) == ('ccv2-native-image', image)
            assert store.read('task', proof['observation_id'])['values']['native_runner_image'] == image
            calls = {name: host.status(key) for name, key in value['calls'].items()}
            assert calls['parent_regression']['release'] == parent
            assert calls['child_regression']['release'] == calls['child_happy']['release'] == child['release']
            for row in calls.values():
                assert row['capability'] == operation and row['provenance']['native_runner_image'] == image
                assert row['effects']['assurance'] == 'container' and 'network_disabled' in row['effects']['enforced']
            assert calls['parent_regression']['outputs'] == profile['regression']['parent_outputs']
            assert calls['child_regression']['outputs'] == expected
            assert calls['child_happy']['outputs'] == profile['happy']['expected_outputs']
            report.update(parent_version=before['version'], child_version=after['version'], operation=operation,
                route=value['route'], runner_image=image, assurance=actual['effects']['assurance'],
                enforced=actual['effects']['enforced'], qualification=proof['observation_id'],
                checks={name: {'key': row['key'], 'release': row['release'], 'outputs': row['outputs'],
                               'runner_image': row['provenance']['native_runner_image'], 'assurance': row['effects']['assurance']}
                        for name, row in calls.items()})
        print(json.dumps(report))
