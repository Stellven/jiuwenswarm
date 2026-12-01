"""Scheduler runtime boundaries with real capsule and verdict records and scripted agent turns."""
import asyncio
import copy
import json
from pathlib import Path

import pytest

from jiuwenswarm.factory import final_binding, node_contract, node_finalize, scheduler, scheduler_actions
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.node_worker import actor_catalog
from jiuwenswarm.factory.run_record import run_record
from jiuwenswarm.factory.scheduler_brief import ccs_root
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import _apply_patch, operator_patch, plan_get, plan_patch, seed_plan

from test_node_contracts import write_contract

CC = 'factory.evidence'


def proposal(node_id, stage='preliminary', fix_turns=2):
    return dict(node_id=node_id, stage=stage, kind='inspect', objective='Capture source evidence',
                outputs=[dict(name='result', kind='evidence', criteria=['Evidence names the relevant source'])],
                ccs=[dict(cc=CC, outputs=['result'], checker=dict(tools=[]))], verifier=dict(review=True),
                node_limits=dict(fix_turns=fix_turns), hands_to='deliver')


def graph_node(store, task, key):
    return next(n for n in plan_get(store, task)['nodes'] if n['node_id'] == key)


def write_task(store, root, task_id, nodes=None, *, parallel=1, fix_turns=2):
    constraints = dict(parallel=dict(max_nodes=parallel), scheduler=dict(max_node_attempts=3))
    if nodes is not None:
        document = dict(format=node_contract.FORMAT, nodes=[proposal(key, fix_turns=fix_turns) for key in nodes])
        # The fixture's normal contract validator requires a deliver leaf.
        document['nodes'].append(dict(node_id='deliver', stage='preliminary', kind='deliver',
                                      objective='Deliver the evidence', predecessors=nodes, hands_to='lab_manager',
                                      outputs=[dict(name='request', kind='lab_request')],
                                      ccs=[dict(cc=CC, outputs=['request'], checker=dict(tools=[]))],
                                      verifier=dict(review=True)))
        contract_id = write_contract(root, document)
        data = Path(contract_id).read_bytes()
        from hashlib import sha256
        digest = sha256(data).hexdigest()
        constraints['contract_sha256'] = digest
    else:
        contract_id = ''
    store.create_task(dict(task_id=task_id, objective='Inspect the source', constraints=constraints,
                           allowed_effects=['process.exec'], budget=dict(max_turns=25, wall_clock_s=600),
                           target='spark-gb10', contract_id=contract_id))
    if nodes is None:
        with store._transaction():
            _apply_patch(store, task_id, {'add': [dict(node_id='hand-written', kind='inspect',
                                                      title='Capture source evidence')]}, 0, 0, seed=True)
    else:
        store.put_artifact(task_id, 'contract', data, 'application/json', None)
        seed_plan(store, store.get_task(task_id))
    store.advance_decision(task_id, 0, {'hypothesis': 'Collect evidence for the task'})


class ScriptedReview:
    identity = 'scheduler runtime fixture'

    def __init__(self, *, fail_capsule=True, fail_node=True):
        self.calls = []
        self.fail_capsule = fail_capsule
        self.fail_node = fail_node

    def __call__(self, prompt, *, role, workspace):
        packet = json.loads(prompt.splitlines()[-1])
        self.calls.append((role, packet['session_id']))
        if role == 'checker':
            fail, self.fail_capsule = self.fail_capsule, False
            rule = dict(rule='source evidence', status='fail' if fail else 'pass', evidence='source record')
            return json.dumps(dict(verdict='fail' if fail else 'pass', rules=[rule],
                                   findings=[dict(severity='major', what='Add source details', evidence='source record')] if fail else []))
        fail, self.fail_node = self.fail_node, False
        issue = dict(severity='blocker', what='Include the source origin', evidence='source record', likely_cause='work')
        return json.dumps(dict(verdict='fail' if fail else 'pass', outputs=[
            dict(output=key, status='pass', evidence='source record') for key in packet['artifacts']],
            issues=[issue] if fail else []))


def decide(checks, task, node, selector, evidence):
    return checks.start(task, node, output=selector, candidates={'result': {'refs': {'evidence_ids': [evidence]}}},
                        step_claim='Captured the source' if selector != 'node' else None, background=False)


@pytest.mark.parametrize('cap', [1, 2], ids=['serial', 'parallel'])
def test_controller_turns_repair_and_rerun(tmp_path, monkeypatch, cap):
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'home'))
    with Store(tmp_path / 'home') as store:
        key, task = 'inspect', 'repair'
        write_task(store, tmp_path, task, [key], parallel=cap)
        reviewer = ScriptedReview()
        checks = NodeChecks(store, reviewer=reviewer)
        calls, actor_queries = [], []

        def runner(home, task_id, node_id, mode='finalize', turn=None, check_id=None, **_):
            with Store(home) as host:
                node = graph_node(host, task_id, node_id)
                prelim = scheduler.preliminary_for(host.get_task(task_id), node,
                                                   scheduler._contracts(host, host.get_task(task_id)))
                calls.append((node_id, mode, check_id))
                if mode == 'finalize':
                    if node_id == 'deliver':
                        # Leave actual delivery to the delivery integration; the checked inspect node is retained.
                        return 69
                    final = node_finalize.draft_final(prelim)
                    result = scheduler.finalize(host, task_id, node_id, final, 'Bind task evidence', turn=turn)
                else:
                    current, _ = scheduler.effective_contract(host, task_id, node, scheduler._contracts(host, host.get_task(task_id)))
                    final = copy.deepcopy(current)
                    final['outputs'][0]['criteria'].append('State the source origin')
                    result = scheduler_actions.revise_final(host, task_id, node_id, final,
                                                           'Address the source-origin issue', turn=turn)
                assert result['admitted'], result
                return 0

        async def facade(request):
            query = json.loads(request.params['query'])
            node = query['node']
            actor_queries.append(node)
            bound = final_binding.frozen_binding(store, task, key)
            assert node['final_contract'] == bound['final_digest']
            assert 'checker' not in node['actor_kits'][CC]['materials']
            evidence = store.append_observation(task, dict(values={'node_id': key, 'source': 'fixture', 'turn': len(actor_queries)}))
            signed = decide(checks, task, key, 'cc:' + CC, evidence['obs_id'])
            if signed['passed']:
                verdict = decide(checks, task, key, 'node', evidence['obs_id'])
                if verdict['passed']:
                    plan_patch(store, task, {'update': [dict(node_id=key, state='done',
                               evidence_ids=[signed['obs_id'], verdict['obs_id']])]}, plan_get(store, task)['rev'], 1)
            yield {'event': 'chat.final'}

        controller = Controller(store=store, facade=facade, scheduler=runner, grants=['process.exec'])
        status = asyncio.run(controller.run(task))
        assert status['outcome'] == 'paused', status
        assert graph_node(store, task, key)['state'] == 'done', status
        assert [mode for node, mode, _ in calls if node == key] == ['finalize', 'revise']
        assert len(actor_queries) == 3
        assert 'capsule_repairs' not in actor_queries[0]
        assert actor_queries[1]['capsule_repairs']['findings'][0]['findings'][0]['what'] == 'Add source details'
        assert actor_queries[1]['final_contract'] == actor_queries[0]['final_contract']
        assert actor_queries[2]['final_contract'] != actor_queries[1]['final_contract']
        assert [role for role, _ in reviewer.calls] == ['checker', 'checker', 'node_verifier', 'checker', 'node_verifier']
        assert len({session for _, session in reviewer.calls}) == len(reviewer.calls)
        record = run_record(store, task)
        row = next(n for n in record['nodes'] if n['node_id'] == key)
        assert record['schema'] == 'factory.run-record/2'
        assert [r['verdict'] for r in row['cc_signoffs']] == ['fail', 'pass', 'pass']
        assert [r['verdict'] for r in row['node_verdicts']] == ['fail', 'pass']
        assert row['cc_signoffs'][-1]['checker_kit_digest'] and row['cc_signoffs'][-1]['tool_rows_digest']
        assert row['node_verdicts'][0]['issues'][0]['what'] == 'Include the source origin'


def test_handwritten_replanned_and_reopened_have_scheduler_finals(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'home'))
    with Store(tmp_path / 'home') as store:
        task, key = 'hand', 'hand-written'
        write_task(store, tmp_path, task)

        def finalize(node_id):
            work = scheduler.next_work(store, task)
            assert node_id in {n['node_id'] for n in work['to_finalize']}
            assert node_id not in {n['node_id'] for n in work['runnable']}
            node = graph_node(store, task, node_id)
            baseline = scheduler.preliminary_for(store.get_task(task), node, None)
            final = node_finalize.draft_final(baseline)
            final['ccs'] = [dict(cc=CC, outputs=['result'], checker=dict(tools=[]))]
            result = scheduler.finalize(store, task, node_id, final, 'Use the evidence capsule')
            assert result['admitted'], result
            node = graph_node(store, task, node_id)
            return scheduler.bind_dispatch(store, task, node)

        first = finalize(key)
        actor = actor_catalog([ccs_root()], store.home / 'ccstore', ['process.exec'], tmp_path, store.home, task, key)
        tool = next(row for row in actor.scan() if row['cc'] == CC)
        assert 'checker' not in tool['materials'] and 'check' not in tool['capabilities']
        assert 'Required checks' not in json.dumps(actor.host.describe(actor.release_for(CC)))
        from jiuwenswarm.ccv2.ccv2 import CCError
        with pytest.raises(CCError):
            actor.material(CC, 'checker')
        with pytest.raises(CCError):
            actor.host.call(actor.release_for(CC), 'check', {})
        operator_patch(store, task, 'reopen', key, 'Fresh evidence is required')
        second = finalize(key)
        assert first['digest'] != second['digest']
        relevant = store.append_observation(task, dict(values={'report': 'need another source'}))
        request = scheduler_actions.request_replan(store, task, key, 'Split source inspection', [relevant['obs_id']],
                                                   plan_patch={'add': [dict(node_id='extra', kind='inspect',
                                                                           title='Inspect the backup source')]})
        assert request['admitted']
        assert scheduler_actions.run_replans(store, task)[0]['outcome'] == 'revised'
        assert finalize('extra')['final_digest']


def test_end_run_after_fix_budget_is_durable(tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'home'))
    with Store(tmp_path / 'home') as store:
        task, key = 'ended', 'inspect'
        write_task(store, tmp_path, task, [key], fix_turns=0)
        final = proposal(key, 'final', fix_turns=0)
        assert scheduler.finalize(store, task, key, final, 'Bind evidence')['admitted']
        checks = NodeChecks(store, reviewer=ScriptedReview())
        evidence = store.append_observation(task, dict(values={'node_id': key, 'source': 'incomplete'}))
        failed = decide(checks, task, key, 'cc:' + CC, evidence['obs_id'])
        assert failed['outcome'] == 'fail', failed['reason']
        assert scheduler_actions.failures(store, task)[0]['check_id'] == failed['obs_id']
        turn = scheduler.issue_turn(store, task, key, 1, mode='revise', check_id=failed['obs_id'], deadline_s=60)
        end = scheduler_actions.end_run(store, task, key, 'No source can confirm the missing evidence',
                                        [evidence['obs_id']], turn=turn['token'])
        assert end['admitted']
        assert scheduler.close_turn(store, task, turn['turn_id'])['outcome'] == 'ended'
        controller = Controller(store=store, facade=object())
        assert asyncio.run(controller.run(task))['outcome'] == 'end_run'
        assert not scheduler.next_work(store, task)['runnable']
        entry = next(a for a in run_record(store, task)['actions'] if a['kind'] == scheduler_actions.END_KIND)
        assert entry['values']['evidence_ids'] == [failed['obs_id'], evidence['obs_id']]
