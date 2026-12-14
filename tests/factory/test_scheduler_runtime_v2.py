"""Scheduler runtime boundaries with real capsule and verdict records and scripted agent turns."""
import asyncio
import copy
import fcntl
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from jiuwenswarm.factory import final_binding, halt_policy, node_contract, node_finalize, scheduler, scheduler_actions
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.node_worker import actor_catalog
from jiuwenswarm.factory.run_record import run_record
from jiuwenswarm.factory.scheduler_brief import ccs_root
from jiuwenswarm.factory.store import Store
from jiuwenswarm.factory.taskgraph import _apply_patch, operator_patch, plan_get, plan_patch, seed_plan

from test_node_contracts import write_contract

CC = 'factory.evidence'


@pytest.fixture(autouse=True)
def isolate_profile(monkeypatch):
    for key in ('FACTORY_HOME', 'FACTORY_TASK_ID', 'FACTORY_WORKSPACE', 'FACTORY_AGENT_ROLE', 'FACTORY_TURN',
                'FACTORY_NODE_ID', 'DOCKER_CMD_PREFIX', 'PYTHONPATH', 'PATH', 'CCV2_PYTHON', 'FACTORY_PYTHON',
                'JIUWENSWARM_DATA_DIR', 'JIUWENSWARM_AGENT_SDK', 'JIUWENSWARM_CODEX_AGENT',
                'JIUWENSWARM_CODEX_AGENT_MCP', 'JIUWENSWARM_CODEX_AGENT_CWD', 'JIUWENSWARM_SKIP_DOTENV'):
        monkeypatch.setenv(key, os.environ.get(key, ''))


def proposal(node_id, stage='preliminary', fix_turns=2):
    return dict(node_id=node_id, stage=stage, kind='inspect', objective='Capture source evidence',
                outputs=[dict(name='result', kind='evidence', criteria=['Evidence names the relevant source'])],
                ccs=[dict(cc=CC, outputs=['result'], checker=dict(tools=[]))], verifier=dict(review=True),
                node_limits=dict(fix_turns=fix_turns), hands_to='deliver')


def graph_node(store, task, key):
    return next(n for n in plan_get(store, task)['nodes'] if n['node_id'] == key)


def write_task(store, root, task_id, nodes=None, *, parallel=1, fix_turns=2, manual_key='hand_written',
               planned_stage='preliminary', halt_after=None):
    constraints = dict(parallel=dict(max_nodes=parallel), scheduler=dict(max_node_attempts=3))
    if halt_after is not None:
        constraints['halt_policy'] = dict(failed_checks_in_a_row=halt_after)
    if nodes is not None:
        document = dict(format=node_contract.FORMAT, nodes=[proposal(key, fix_turns=fix_turns) for key in nodes])
        # The fixture's normal contract validator requires a deliver leaf.
        document['nodes'].append(dict(node_id='deliver', stage='preliminary', kind='deliver',
                                      objective='Deliver the evidence', predecessors=nodes, hands_to='lab_manager',
                                      outputs=[dict(name='request', kind='lab_request')],
                                      ccs=[dict(cc=CC, outputs=['request'], checker=dict(tools=[]))],
                                      verifier=dict(review=True)))
        if planned_stage is None:
            for node in document['nodes']:
                node.pop('stage', None)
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
            _apply_patch(store, task_id, {'add': [dict(node_id=manual_key, kind='inspect',
                                                      title='Capture source evidence')]}, 0, 0, seed=True)
    else:
        store.put_artifact(task_id, 'contract', data, 'application/json', None)
        seed_plan(store, store.get_task(task_id))
    store.advance_decision(task_id, 0, {'hypothesis': 'Collect evidence for the task'})


class ScriptedReview:
    identity = 'scheduler runtime fixture'

    def __init__(self, *, fail_capsule=2, fail_node=True):
        self.calls = []
        self.capsule_failures = fail_capsule
        self.fail_node = fail_node

    def __call__(self, prompt, *, role, workspace):
        packet = json.loads(prompt.splitlines()[-1])
        self.calls.append((role, packet['session_id']))
        if role == 'checker':
            fail = self.capsule_failures > 0
            self.capsule_failures -= int(fail)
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
@pytest.mark.parametrize(('handwritten', 'fail_node', 'halt_after'),
                         [(False, False, None), (False, True, None), (True, True, None), (False, True, 1)],
                         ids=['repair-in-place', 'declared-revision', 'handwritten-revision', 'whole-node-halt'])
def test_controller_turns_repair_and_rerun(tmp_path, monkeypatch, cap, handwritten, fail_node, halt_after):
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'home'))
    with Store(tmp_path / 'home') as store:
        key, task = ('inspect-source' if handwritten else 'inspect'), 'repair'
        peer = 'inspect-peer' if handwritten else 'inspect_peer'
        keys = [key, peer] if cap == 2 else [key]
        write_task(store, tmp_path, task, None if handwritten else keys, parallel=cap, manual_key=key,
                   halt_after=halt_after)
        if handwritten and cap == 2:
            plan_patch(store, task, {'add': [dict(node_id=peer, kind='inspect', title='Inspect the peer')]},
                       plan_get(store, task)['rev'], 1)
        reviewer = ScriptedReview(fail_node=fail_node)
        reviews = {key: NodeChecks(store, reviewer=reviewer),
                   peer: NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))}
        calls, actor_queries, rejected_parts, inflight = [], [], [], set()
        overlap = False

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
                    if handwritten:
                        final['ccs'] = [dict(cc=CC, outputs=['result'], checker=dict(tools=[]))]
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
            nonlocal overlap
            node = query.get('node')
            if node is None:
                yield {'event': 'chat.final'}
                return
            actor_node = node['node_id']
            if actor_node == key:
                actor_queries.append(node)
            inflight.add(actor_node)
            overlap |= len(inflight) > 1
            await asyncio.sleep(0.05)
            bound = final_binding.frozen_binding(store, task, actor_node)
            assert node['final_contract'] == bound['final_digest']
            assert 'checker' not in node['actor_kits'][CC]['materials']
            evidence = store.append_observation(task, dict(values={'node_id': actor_node, 'source': 'fixture',
                                                                    'turn': len(actor_queries)}))
            signed = decide(reviews[actor_node], task, actor_node, 'cc:' + CC, evidence['obs_id'])
            if not signed['passed']:
                rejected_parts.append(signed)
                assert not halt_policy.find(store, task, plan_get(store, task)['nodes'], store.get_task(task))
            if signed['passed']:
                verdict = decide(reviews[actor_node], task, actor_node, 'node', evidence['obs_id'])
                if verdict['passed']:
                    plan_patch(store, task, {'update': [dict(node_id=actor_node, state='done',
                               evidence_ids=[signed['obs_id'], verdict['obs_id']])]}, plan_get(store, task)['rev'], 1)
            inflight.remove(actor_node)
            yield {'event': 'chat.final'}

        controller = Controller(store=store, facade=facade, scheduler=runner, grants=['process.exec'])
        status = asyncio.run(controller.run(task))
        assert len({part['key'] for part in rejected_parts}) == 2
        assert actor_queries[2]['final_contract'] == actor_queries[0]['final_contract']
        assert [part['obs_id'] for part in rejected_parts] == [
            query['capsule_repairs']['findings'][0]['obs_id'] for query in actor_queries[1:3]]
        if not handwritten:
            record = run_record(store, task)
            row = next(n for n in record['nodes'] if n['node_id'] == key)
            repairs = [a['values'] for a in record['actions'] if a['kind'] == scheduler_actions.FIX_TURN_KIND]
            assert [r['used'] for r in repairs] == [1, 2]
            assert [r['signoffs'] for r in repairs] == [[part['obs_id']] for part in rejected_parts]
        if halt_after is not None:
            assert status['outcome'] == 'paused' and 'halted for an operator' in status['stop_reason'], status
            assert [mode for node, mode, _ in calls if node == key] == ['finalize']
            assert [r['verdict'] for r in row['node_verdicts']] == ['fail']
            halts = halt_policy._observations(store, task, 'operator_halt')
            assert [v['evidence'] for _, v in halts] == [[row['node_verdicts'][0]['obs_id']]]
            return
        assert not halt_policy._observations(store, task, 'operator_halt')
        if not handwritten:
            assert status['outcome'] == 'paused', status
        assert all(graph_node(store, task, node)['state'] == 'done' for node in keys), status
        assert overlap is (cap == 2)
        if not fail_node:
            assert [mode for node, mode, _ in calls if node == key] == ['finalize']
            assert len(actor_queries) == 3
            assert [r['verdict'] for r in row['cc_signoffs']] == ['fail', 'fail', 'pass']
            assert [r['verdict'] for r in row['node_verdicts']] == ['pass']
            return
        assert [mode for node, mode, _ in calls if node == key] == ['finalize', 'revise']
        assert len(actor_queries) == 4
        assert 'capsule_repairs' not in actor_queries[0]
        assert actor_queries[1]['capsule_repairs']['findings'][0]['findings'][0]['what'] == 'Add source details'
        assert actor_queries[1]['final_contract'] == actor_queries[0]['final_contract']
        assert actor_queries[2]['final_contract'] == actor_queries[1]['final_contract']
        assert actor_queries[3]['final_contract'] != actor_queries[2]['final_contract']
        repair = actor_queries[3]['worker_brief']
        previous = repair['previous_failure']
        assert previous['obs_id'] == repair['failed_check'] == repair['evidence_ids'][0]
        assert (previous['output'], previous['outcome']) == ('node', 'fail')
        assert previous['issues'][0]['what'] == 'Include the source origin'
        assert len(previous['candidate_digests']['result']) == 64
        assert {'subjects', 'measurements', 'checker_kit', 'packet'}.isdisjoint(previous)
        assert [role for role, _ in reviewer.calls] == ['checker', 'checker', 'checker', 'node_verifier', 'checker', 'node_verifier']
        assert len({session for _, session in reviewer.calls}) == len(reviewer.calls)
        if handwritten:
            final = final_binding.require_final(store, task, key, purpose='verify closed node')
            assert final['node_id'] == key
            assert final['final']['node_id'] == scheduler.contract_node_id(key)
            assert final['reopen'] is not None
            return
        assert record['schema'] == 'factory.run-record/2'
        assert [r['verdict'] for r in row['cc_signoffs']] == ['fail', 'fail', 'pass', 'pass']
        assert [r['verdict'] for r in row['node_verdicts']] == ['fail', 'pass']
        assert row['cc_signoffs'][-1]['checker_kit_digest'] and row['cc_signoffs'][-1]['tool_rows_digest']
        assert row['node_verdicts'][0]['issues'][0]['what'] == 'Include the source origin'


@pytest.mark.parametrize('key', ['hand_written', 'hand-written'])
def test_handwritten_replanned_and_reopened_have_scheduler_finals(tmp_path, monkeypatch, key):
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'home'))
    with Store(tmp_path / 'home') as store:
        task = 'hand'
        write_task(store, tmp_path, task, manual_key=key)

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


def test_scheduler_turn_profiles_keep_parallel_tokens_separate(tmp_path, monkeypatch):
    import tomllib
    from jiuwenswarm.factory.scheduler_agent import configure

    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'private-model-api-key')
    monkeypatch.setenv('FACTORY_SCHEDULER_NODE_ID', 'one')
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', 'one.fixture')
    first = configure(tmp_path, 'scope')
    monkeypatch.setenv('FACTORY_SCHEDULER_NODE_ID', 'two')
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', 'two.fixture')
    second = configure(tmp_path, 'scope')
    assert first.parent != second.parent
    for path, node in [(first, 'one'), (second, 'two')]:
        raw = path.read_text(encoding='utf-8')
        config = tomllib.loads(raw)['mcp_servers']['cc']
        assert config['env']['FACTORY_SCHEDULER_NODE_ID'] == node
        assert 'FACTORY_SCHEDULER_TURN' in config['env_vars']
        assert f'{node}.fixture' not in raw and 'private-model-api-key' not in raw
        assert 'FACTORY_AGENT_API_KEY' not in config['env_vars']
        if os.name != 'nt':
            assert path.stat().st_mode & 0o077 == 0


def test_scheduler_turn_routes_to_native_runtime_and_keeps_evidence(tmp_path, monkeypatch):
    import tomllib
    from jiuwenswarm.factory import agent_runtime, scheduler_agent

    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'scheduler-model')
    monkeypatch.setenv('FACTORY_SCHEDULER_TURN', 'private-turn-token')
    monkeypatch.setenv('FACTORY_AGENT_API_KEY', 'private-model-api-key')

    async def native_stream(request, mcp, *, role):
        assert role == 'scheduler' and request.params['model_name'] == 'scheduler-model'
        assert request.session_id == 'scope-scheduler-schedule-2'
        assert json.loads(request.params['query'])['failed_check'] == 'check-1'
        config = tomllib.loads(mcp.read_text(encoding='utf-8'))['mcp_servers']['cc']
        assert config['env']['FACTORY_SCHEDULER_NODE_ID'] == 'schedule'
        assert [os.environ[key] for key in config['env_vars'] if key == 'FACTORY_SCHEDULER_TURN'] == ['private-turn-token']
        yield dict(event_type='chat.tool_call', session_id=request.session_id,
                   tool_call=dict(name='cc.cc_call', tool_call_id='test'))
        yield dict(event_type='chat.final', session_id=request.session_id, content='revised private-model-api-key')

    monkeypatch.setattr(agent_runtime, 'runtime_stream', native_stream)
    assert asyncio.run(scheduler_agent.turn(tmp_path, 'scope', 'schedule', 2, mode='revise', check_id='check-1')) == 'ok'
    entries = [json.loads(line) for line in (tmp_path / 'sessions/scope.scheduler.jsonl').read_text().splitlines()]
    assert entries[0]['model'] == 'scheduler-model' and entries[-1]['event'] == 'turn.end'
    assert entries[0]['session_id'] == 'scope-scheduler-schedule-2'
    assert [entry['event_type'] for entry in entries[1:-1]] == ['chat.tool_call', 'chat.final']
    assert entries[-2]['content'] == 'revised <redacted>'


def test_actor_node_mcp_preserves_other_profiles(tmp_path, monkeypatch):
    import tomllib
    from jiuwenswarm.factory.controller import configure_agent

    task = dict(task_id='isolated', allowed_effects=['process.exec'])
    monkeypatch.setenv('JIUWENSWARM_DATA_DIR', str(tmp_path / 'already-configured'))
    monkeypatch.setenv('FACTORY_NODE_ID', 'operator-node')
    for node_id in ('first', 'second'):
        checkout = tmp_path / node_id
        checkout.mkdir()
        config = configure_agent(task, ['process.exec'], tmp_path, node_id=node_id, cwd=checkout)
        assert config.name == f'isolated-{node_id}.toml'
        env = tomllib.loads(config.read_text(encoding='utf-8'))['mcp_servers']['cc']['env']
        assert env['FACTORY_NODE_ID'] == node_id and env['FACTORY_WORKSPACE'] == str(checkout)
    assert os.environ['JIUWENSWARM_DATA_DIR'] == str(tmp_path / 'already-configured')
    assert os.environ['FACTORY_NODE_ID'] == 'operator-node'


def test_builder_is_visible_only_in_its_fresh_admitted_node_session(tmp_path):
    from jiuwenswarm.ccv2.ccv2 import CCError

    key, builder = 'build_candidate', 'factory.builder'
    with Store(tmp_path / 'home') as store:
        task_id = 'build-scope'
        task = store.create_task(dict(task_id=task_id, objective='Build the engine', target='spark-gb10',
                                      allowed_effects=['process.exec'], budget={'max_turns': 20, 'wall_clock_s': 600}))
        with store._transaction():
            _apply_patch(store, task_id, {'add': [dict(node_id=key, kind='build', title='Build the engine',
                                                       capability=builder + '.submit')]}, 0, 0, seed=True)

        def bind():
            preliminary = scheduler.preliminary_for(task, graph_node(store, task_id, key), None)
            final = node_finalize.draft_final(preliminary)
            final['ccs'] = [dict(cc=builder, outputs=['result'], checker={'tools': []})]
            result = scheduler.finalize(store, task_id, key, final, 'Bind the Builder to its build node')
            assert result['admitted'], result
            return scheduler.bind_dispatch(store, task_id, graph_node(store, task_id, key))

        def catalog(node_id=None):
            return actor_catalog([ccs_root()], store.home / 'ccstore', ['process.exec'], tmp_path,
                                 store.home, task_id, node_id)

        first = bind()
        old = catalog(key)
        coordination = catalog()
        assert 'factory.evidence' in {entry['cc'] for entry in coordination.scan()}
        with pytest.raises(CCError, match='task-coordination session.*factory.evidence.plan_next') as denied:
            coordination.release_for(builder)
        assert denied.value.code == 'UNKNOWN_CC'
        controller = Controller(store=store)
        query = json.loads(controller._message(task, controller._load(task_id)))
        assert 'scheduler-bound actor session' in query['scope']
        assert 'factory.evidence.plan_next' in query['scope'] and not query['next_work']['runnable']

        operator_patch(store, task_id, 'reopen', key, 'Build candidate needs a fresh dispatch')
        second = bind()
        assert first['digest'] != second['digest']
        with pytest.raises(ValueError, match='dispatch binding is no longer current'):
            old.host.call(old.release_for(builder), 'status', {'attempt_id': 'superseded-session'})
        fresh = catalog(key)
        assert fresh.dispatch_digest == second['digest']
        declaration = fresh.host.describe(fresh.release_for(builder))
        assert set(declaration['capabilities']) == {'submit', 'status', 'result', 'cancel', 'inspect_checkout'}
        assert 'methodology' in declaration['materials']


def test_replan_updates_dependency_and_keeps_planner_obligations(tmp_path):
    from jiuwenswarm.factory.run_pause import current, resume

    with Store(tmp_path / 'home') as store:
        task, key = 'replan', 'inspect'
        write_task(store, tmp_path, task, [key])
        evidence = store.append_observation(task, dict(values={'node_id': key, 'reason': 'need a backup source'}))
        result = scheduler_actions.request_replan(store, task, key, 'Inspect the backup source first',
                  [evidence['obs_id']], plan_patch={
                      'add': [dict(node_id='backup', kind='inspect', title='Inspect the backup source')],
                      'update': [dict(node_id=key, depends_on=['backup'])]})
        assert result['admitted']
        assert scheduler_actions.run_replans(store, task)[0]['outcome'] == 'revised'
        assert not current(store, task)
        work = scheduler.next_work(store, task)
        assert [n['node_id'] for n in work['to_finalize']] == ['backup']
        assert graph_node(store, task, key)['depends_on'] == ['backup']
        result = scheduler_actions.request_replan(store, task, key, 'Drop an assigned node', [evidence['obs_id']],
                                                   plan_patch={'cancel': [dict(node_id=key)]})
        assert result['admitted']  # the graph is validated atomically when this request is applied
        response, = scheduler_actions.run_replans(store, task)
        assert response['outcome'] == 'error' and 'stays covered' in response['error']
        assert graph_node(store, task, key)['state'] == 'proposed'
        resume(store, task, 'fixture cleanup')


def test_actor_review_model_matches_host_configuration(tmp_path, monkeypatch):
    import tomllib
    from jiuwenswarm.factory.controller import configure_agent

    monkeypatch.setenv('FACTORY_REVIEW_MODEL', 'model-configured-for-task')
    monkeypatch.setenv('FACTORY_REVIEW_TIMEOUT', '72')
    monkeypatch.setenv('FACTORY_VERIFY_TIMEOUT', '44')
    monkeypatch.setenv('FACTORY_REVIEW_OPENAI_BASE_URL', 'https://review.invalid/v1')
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY', 'fixture-review-key')
    monkeypatch.setenv('FACTORY_REVIEW_API_KEY_FILE', str(tmp_path / 'fixture-review-key-file'))
    config = configure_agent(dict(task_id='review', allowed_effects=['process.exec']), ['process.exec'], tmp_path, 'node')
    cc = tomllib.loads(config.read_text())['mcp_servers']['cc']
    env = cc['env']
    assert env['FACTORY_REVIEW_MODEL'] == 'model-configured-for-task'
    assert env['FACTORY_REVIEW_TIMEOUT'] == '72'
    assert env['FACTORY_VERIFY_TIMEOUT'] == '44'
    assert {'FACTORY_REVIEW_OPENAI_BASE_URL', 'FACTORY_REVIEW_API_KEY', 'FACTORY_REVIEW_API_KEY_FILE'} <= set(cc['env_vars'])
    assert 'FACTORY_REVIEW_API_KEY' not in env and 'fixture-review-key' not in config.read_text()
    assert {'FACTORY_AGENT_API_KEY', 'FACTORY_AGENT_API_KEY_FILE'}.isdisjoint(cc['env_vars'])


def test_run_record_rejects_legacy_per_output_verdict(tmp_path):
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, 'legacy', ['inspect'])
        store.append_observation('legacy', dict(kind='node_check', values=dict(
            format='factory.node-check/3', node_id='inspect', output='result', passed=True, state='finished')))
        with pytest.raises(ValueError, match='Legacy node_check observation'):
            run_record(store, 'legacy')


def test_as_written_declaration_still_gets_a_stricter_scheduler_final(tmp_path):
    with Store(tmp_path / 'home') as store:
        task_id, key = 'as_written', 'inspect'
        write_task(store, tmp_path, task_id, [key], planned_stage=None)
        node = graph_node(store, task_id, key)
        assert not scheduler.next_work(store, task_id)['runnable']
        task = store.get_task(task_id)
        preliminary = scheduler.preliminary_for(task, node, node_contract.for_task(task))
        final = node_finalize.draft_final(preliminary)
        final['outputs'][0]['criteria'].append('Record the source repository and revision')
        result = scheduler.finalize(store, task_id, key, final, 'Record reproducible source provenance')
        assert result['admitted'], result
        binding = scheduler.bind_dispatch(store, task_id, graph_node(store, task_id, key))
        assert binding['final_digest'] == result['digest']
        assert final_binding.current_final(store, task_id, key)['final'] == final
        assert binding['contract_sha256'] == task['constraints']['contract_sha256']

        # A byte change outside the node declaration also invalidates the operative task pin.
        contract_path = Path(task['contract_id'])
        contract_path.write_bytes(contract_path.read_bytes() + b'\n')
        with pytest.raises(ValueError, match='pinned task contract changed'):
            final_binding.require_binding_current(store, task_id, key, binding)


@pytest.mark.parametrize('parallel', [1, 2], ids=['serial', 'parallel'])
@pytest.mark.parametrize('error', ['TURN_FAILED', 'SIGN_IN_REQUIRED', 'SUBSCRIPTION_REQUIRED'])
def test_prework_provider_failure_preserves_repair_budget(tmp_path, monkeypatch, parallel, error):
    from jiuwenswarm.factory import run_pause
    from jiuwenswarm.factory.cli import readonly_status

    key, task_id = 'inspect', 'provider'
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path / 'home'))
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [key], parallel=parallel)
        store._db.execute('UPDATE tasks SET budget=? WHERE task_id=?',
                          (json.dumps(dict(max_turns=1, wall_clock_s=600)), task_id))
        final = proposal(key, 'final')
        assert scheduler.finalize(store, task_id, key, final, 'Inspect the source')['admitted']
        evidence = store.append_observation(task_id, dict(values=dict(node_id=key, text='candidate')))
        checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=1))
        assert not decide(checks, task_id, key, 'cc:' + CC, evidence['obs_id'])['passed']

        async def unavailable(request):
            assert json.loads(request.params['query'])['node']['capsule_repairs']['used'] == 0
            # Concurrent evidence from a different node cannot charge this repair turn.
            store.append_observation(task_id, dict(values=dict(node_id='sibling', text='progress')))
            yield dict(event_type='chat.error', code=error, error=error)
            yield dict(is_complete=True)

        ctrl = Controller(store=store, grants=['process.exec'], facade=unavailable)
        result = asyncio.run(ctrl.run(task_id))
        assert result['outcome'] == 'paused' and error in result['stop_reason']
        assert result['budget_used']['turns'] == 0
        assert scheduler_actions.fix_progress(store, task_id, graph_node(store, task_id, key), final)['used'] == 0
        dump = store.dump(task_id)
        dump['_meta'] = dict(controller_state=ctrl._load(task_id))
        assert readonly_status(dump)['budget_used']['turns'] == 0
        assert scheduler.finalize_brief(store, task_id, key)['budget_left']['turns'] == 1
        assert run_pause.unworked_turns(store, task_id, key) == {1}
        assert any(a['kind'] == run_pause.ACTOR_UNAVAILABLE for a in run_record(store, task_id)['actions'])

        async def interrupted_after_output(request):
            assert json.loads(request.params['query'])['instructions']
            yield dict(event_type='chat.delta', content='I inspected the input')
            yield dict(event_type='chat.error', code='TURN_FAILED', error='TURN_FAILED')
            yield dict(is_complete=True)

        ctrl.lift_pause(task_id, 'actor service available')
        ctrl.facade = interrupted_after_output
        result = asyncio.run(ctrl.run(task_id))
        assert result['outcome'] == 'partial' and result['budget_used']['turns'] == 1
        assert run_pause.unworked_turns(store, task_id, key) == {1}
        assert scheduler_actions.fix_progress(store, task_id, graph_node(store, task_id, key), final)['used'] == 1


@pytest.mark.parametrize('parallel', [1, 2], ids=['serial', 'parallel'])
def test_controller_closes_verified_node_after_interrupted_last_actor_turn(tmp_path, parallel):
    key, task_id = 'inspect', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [key], parallel=parallel)
        store._db.execute('UPDATE tasks SET budget=? WHERE task_id=?',
                          (json.dumps(dict(max_turns=1, wall_clock_s=600)), task_id))
        assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
        operator_patch(store, task_id, 'hold', 'deliver', 'Delivery needs operator approval')
        checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))
        receipts = []

        async def actor(request):
            assert not receipts, 'A verifier pass must not require another actor turn'
            item = json.loads(request.params['query'])['node']
            assert item['node_id'] == key
            evidence = store.append_observation(task_id, dict(values=dict(node_id=key, source='pinned fixture')))
            for selector in ('cc:' + CC, 'node'):
                result = decide(checks, task_id, key, selector, evidence['obs_id'])
                assert result['passed'], result
                receipts.append(result['obs_id'])
            # The check was saved, but the worker never published a closure decision.
            yield dict(event_type='chat.delta', content='Verified')
            yield dict(event_type='chat.error', code='TURN_FAILED')

        ctrl = Controller(store=store, grants=['process.exec'], facade=actor)
        status = asyncio.run(ctrl.run(task_id))
        graph = plan_get(store, task_id)
        assert graph_node(store, task_id, key)['state'] == 'done'
        assert graph_node(store, task_id, key)['evidence_ids'] == receipts
        event = graph['history'][-1]
        assert event['origin'] == 'scheduler' and event['decision_rev'] == 0
        assert event['patch'] == {'complete': [dict(node_id=key, evidence_ids=receipts)]}
        assert run_record(store, task_id)['graph'] == graph
        assert status['budget_used']['turns'] == 1
        assert scheduler_actions.complete_verified_node(store, task_id) is None
        assert plan_get(store, task_id) == graph


@pytest.mark.parametrize('parallel', [1, 2], ids=['serial', 'parallel'])
def test_capped_run_halt_precedes_verified_completion(tmp_path, parallel):
    key, task_id = 'inspect', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [key], parallel=parallel)
        store._db.execute('UPDATE tasks SET budget=? WHERE task_id=?',
                          (json.dumps(dict(max_turns=1, wall_clock_s=600)), task_id))
        assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
        operator_patch(store, task_id, 'hold', 'deliver', 'Delivery needs operator approval')
        checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))
        failures = []

        async def actor(request):
            assert not failures, 'Recovery should use the recorded verdict'
            assert json.loads(request.params['query'])['node_id'] == key
            for _ in range(2):
                failed = store.append_observation(task_id, dict(kind='capped_run', values=dict(
                    node_id=key, recipe='verify', outcome='failed', error=dict(code='CHECK_FAILED'))))
                failures.append(failed['obs_id'])
            evidence = store.append_observation(task_id, dict(values=dict(node_id=key, source='pinned fixture')))
            for selector in ('cc:' + CC, 'node'):
                assert decide(checks, task_id, key, selector, evidence['obs_id'])['passed']
            yield dict(event_type='chat.final')

        ctrl = Controller(store=store, grants=['process.exec'], facade=actor)
        status = asyncio.run(ctrl.run(task_id))
        assert status['outcome'] == 'paused' and '2 verify runs of inspect failed' in status['stop_reason']
        assert graph_node(store, task_id, key)['state'] != 'done'
        _, halt = halt_policy._observations(store, task_id, 'operator_halt')[0]
        assert halt['evidence'] == failures
        assert (store.home / 'HALT.md').is_file()

        asyncio.run(ctrl.run(task_id))
        assert graph_node(store, task_id, key)['state'] == 'done'
        assert len(halt_policy._observations(store, task_id, 'operator_halt')) == 1


def test_serial_terminal_decision_precedes_capped_run_halt(tmp_path):
    key, task_id = 'inspect', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [key])
        for _ in range(2):
            failed = store.append_observation(task_id, dict(kind='capped_run', values=dict(
                node_id=key, recipe='verify', outcome='failed', error=dict(code='CHECK_FAILED'))))
        store.advance_decision(task_id, 1, dict(action=dict(type='reject'), evidence_ids=[failed['obs_id']]))

        async def actor(_):
            pytest.fail('The stored terminal decision should finish without an actor turn')
            yield

        status = asyncio.run(Controller(store=store, grants=['process.exec'], facade=actor).run(task_id))
        assert status['outcome'] == 'reject'
        assert not halt_policy._observations(store, task_id, 'operator_halt')


def test_startup_recovers_all_verified_nodes_before_worker_preflight(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_AGENT_OPENAI_BASE_URL', raising=False)
    monkeypatch.delenv('FACTORY_ACTOR_MODEL', raising=False)
    verified, unfinished, task_id = ['inspect', 'peer'], 'unfinished', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [*verified, unfinished])
        for key in [*verified, unfinished]:
            assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
        checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))
        for key in verified:
            evidence = store.append_observation(task_id, dict(values=dict(node_id=key)))
            for selector in ('cc:' + CC, 'node'):
                assert decide(checks, task_id, key, selector, evidence['obs_id'])['passed']

        status = asyncio.run(Controller(store=store, grants=['process.exec']).run(task_id))
        assert status['outcome'] == 'paused' and 'FACTORY_ACTOR_MODEL' in status['stop_reason']
        assert status['budget_used']['turns'] == 0
        assert all(graph_node(store, task_id, key)['state'] == 'done' for key in verified)
        assert graph_node(store, task_id, unfinished)['state'] != 'done'


@pytest.mark.parametrize(('case', 'governed'), [
    ('custody', True), ('expired-terminal', True), ('parallel-terminal', True),
    ('serial-no-longer-terminal', True), ('parallel-no-longer-terminal', True),
    ('custody', False), ('expired-terminal', False), ('parallel-terminal', False),
], ids=['custody', 'expired-terminal', 'parallel-terminal', 'serial-no-longer-terminal',
        'parallel-no-longer-terminal', 'native-custody', 'native-expired-terminal', 'native-parallel-terminal'])
def test_governed_cli_uses_native_terminal_path(tmp_path, monkeypatch, capsys, case, governed):
    from jiuwenswarm.factory import cli, controller, operator_preflight, parallel, taskgraph

    home, task_id = tmp_path / 'home', 'terminal'
    is_parallel = case.startswith('parallel')
    lost_terminal = case.endswith('no-longer-terminal')
    constraints = {'parallel': {'max_nodes': 2, 'worktrees': not lost_terminal}} if is_parallel else {}
    if case == 'custody':
        constraints['lab_delivery'] = 'custody'
    source = {'subpath': 'local', 'pre_integration_commit': 'a' * 40} if case == 'parallel-terminal' else {}
    for name in (operator_preflight.LAUNCH_ENVIRONMENT, 'FACTORY_AGENT_OPENAI_BASE_URL',
                 'FACTORY_REVIEW_OPENAI_BASE_URL', 'FACTORY_SCHEDULER_MODEL', 'FACTORY_ACTOR_MODEL',
                 'FACTORY_REVIEW_MODEL', 'FACTORY_REVIEW_CMD'):
        monkeypatch.delenv(name, raising=False)
    if governed:
        monkeypatch.setenv(operator_preflight.LAUNCH_ENVIRONMENT, 'bluezone-worker')

    def no_dispatch(*args, **kwargs):
        pytest.fail('A worker crossed the offline admission boundary')

    with Store(home) as store:
        store.create_task(dict(task_id=task_id, objective='Offline terminal recovery', constraints=constraints,
                               source=source, allowed_effects=['process.exec'],
                               budget={'max_turns': 10, 'wall_clock_s': 30}))
        ctrl = Controller(store=store, grants=['process.exec'], facade=no_dispatch, scheduler=no_dispatch,
                          clock=lambda: 100.)
        monkeypatch.setattr(controller, 'Controller', lambda *args, **kwargs: ctrl)
        if case == 'custody':
            binding = dict(node_id='deliver', digest='dispatch', final_digest='f' * 64)
            receipt = store.append_observation(task_id, dict(obs_id='labreq-fixture:request', kind='lab_request',
                values=dict(request_id='labreq-fixture', delivery=dict(node_id='deliver', dispatch=binding['digest'],
                            final_digest=binding['final_digest'], custody=True))))
            node = dict(node_id='deliver', kind='deliver', state='done', evidence_ids=[receipt['obs_id']],
                        final_contract=binding['final_digest'], check={'outputs': [{'name': 'delivery', 'kind': 'lab_request'}]},
                        depends_on=[])
            monkeypatch.setattr(taskgraph, 'plan_get', lambda *_: {'nodes': [node], 'rev': 2, 'edges': []})
            monkeypatch.setattr(scheduler, 'next_work', lambda *_: dict(delivered=True, to_finalize=[], runnable=[]))
            monkeypatch.setattr(final_binding, 'frozen_binding', lambda *_: binding)
            monkeypatch.setattr(final_binding, 'require_binding_current', lambda *_: None)
            assert ctrl._custody_complete(store.get_task(task_id))
            assert not ctrl._terminal_ready(task_id)
        else:
            evidence = store.append_observation(task_id, dict(values={'evidence': 'fixture'}))
            store.advance_decision(task_id, 0, dict(action={'type': 'reject'}, evidence_ids=[evidence['obs_id']]))
            assert ctrl._terminal_ready(task_id)

        state = ctrl._load(task_id)
        if case == 'expired-terminal':
            state['active_s'] = 30
        if case != 'custody':
            state['parallel_stuck'] = {'retired': 'obsolete reason'}
        ctrl._save(task_id, state)

        cleanup = []
        if case == 'parallel-terminal':
            def integrate(host, task, checkout, commit):
                assert (host, task, checkout, commit) == (store, task_id, home / 'agent-workspace/local', 'a' * 40)
                cleanup.append('integrate')
                return {'obs_id': 'integration-fixture'}

            def remove(host, task, *, all_idle):
                assert (host, task, all_idle) == (store, task_id, True)
                cleanup.append('remove_node_worktrees')
                return []

            monkeypatch.setattr(parallel, 'integrate', integrate)
            monkeypatch.setattr(parallel, 'remove_node_worktrees', remove)

        if lost_terminal:
            housekeeping = ctrl._scheduler_requests

            def supersede(*args, **kwargs):
                result = housekeeping(*args, **kwargs)
                store.advance_decision(task_id, 1, {'hypothesis': 'Further evidence is needed'})
                return result

            monkeypatch.setattr(ctrl, '_scheduler_requests', supersede)

        command = ['--home', str(home), 'run', task_id, '--grant', 'process.exec']
        with monkeypatch.context() as cli_call:
            cli_call.setattr(store, 'close', lambda: None)
            if lost_terminal:
                with pytest.raises(SystemExit) as error:
                    cli.main(command)
                assert error.value.code == 69
                assert 'node-verifier model_missing' in capsys.readouterr().err
            else:
                cli.main(command)
                assert not capsys.readouterr().err
        state = ctrl._load(task_id)
        expected = {'custody': 'delivered', 'expired-terminal': 'partial', 'parallel-terminal': 'reject'}
        assert state['outcome'] == expected.get(case, 'paused')
        assert state['turns'] == 0
        assert cleanup == (['integrate', 'remove_node_worktrees'] if case == 'parallel-terminal' else [])
        if case != 'custody':
            assert state['parallel_stuck'] == {}
        if case == 'parallel-terminal':
            assert state['integration'] == 'integration-fixture'


@pytest.mark.parametrize('cap', [1, 2], ids=['serial', 'parallel'])
def test_governed_preflight_blocks_model_bearing_scheduler_housekeeping(tmp_path, monkeypatch, cap):
    from jiuwenswarm.factory.controller import WorkerPreflightFailed

    def no_model(*_):
        pytest.fail('An unadmitted run invoked its replanner')

    def deny():
        raise WorkerPreflightFailed('Unavailable model roles')

    with Store(tmp_path / 'home') as store:
        task_id, node_id = 'replan', 'inspect'
        write_task(store, tmp_path, task_id, [node_id], parallel=cap)
        evidence = store.append_observation(task_id, dict(values={'node_id': node_id}))
        request = scheduler_actions.request_replan(store, task_id, node_id, 'Replan the inspection',
                                                    [evidence['obs_id']])
        assert request['admitted']
        monkeypatch.setattr(scheduler_actions, '_replanner', lambda: no_model)
        ctrl = Controller(store=store, grants=['process.exec'])
        with pytest.raises(WorkerPreflightFailed, match='Unavailable model roles'):
            asyncio.run(ctrl.run(task_id, resume_reason='Review the replan', worker_preflight=deny))
        assert [row['obs_id'] for row in scheduler_actions.open_replans(store, task_id)] == [request['request_id']]
        assert not scheduler_actions._records(store, task_id, scheduler_actions.REPLAN_DONE_KIND)
        state = ctrl._load(task_id)
        assert state['outcome'] == 'paused' and state['turns'] == 0


@pytest.mark.parametrize(('action', 'control', 'closed', 'exit_code'), [
    ('run', None, ('inspect', 'peer'), 69),
    ('resume', 'paused', ('inspect', 'peer'), 69),
    ('run', 'paused', (), 0),
    ('resume', 'no-run', (), 0),
    ('resume', 'no-grant', (), 2),
    ('resume', 'locked', (), 2),
    ('run', 'held', ('peer',), 69),
    ('run', 'stale', ('peer',), 69),
    ('run', 'terminal', (), 0),
], ids=['run', 'resume', 'paused', 'pause-only', 'missing-grant', 'lock-contention', 'held', 'stale', 'terminal'])
def test_governed_launch_recovers_current_signed_nodes_before_model_admission(
        tmp_path, action, control, closed, exit_code):
    from jiuwenswarm.factory import run_pause

    task_id, home = 'recover', tmp_path / 'home'
    with Store(home) as store:
        write_task(store, tmp_path, task_id, ['inspect', 'peer', 'unfinished'])
        for key in ('inspect', 'peer', 'unfinished'):
            assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
        checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))
        signatures = {}
        for key in ('inspect', 'peer'):
            evidence = store.append_observation(task_id, dict(values=dict(node_id=key)))
            decisions = [decide(checks, task_id, key, selector, evidence['obs_id']) for selector in ('cc:' + CC, 'node')]
            assert all(decision['passed'] for decision in decisions)
            signatures[key] = {decision['obs_id'] for decision in decisions}
        if control in {'paused', 'no-run', 'no-grant', 'locked'}:
            run_pause.pause(store, task_id, 'Inspect the verified outputs')
        elif control == 'held':
            operator_patch(store, task_id, 'hold', 'inspect', 'Keep this node held')
        elif control == 'stale':
            operator_patch(store, task_id, 'reopen', 'inspect', 'Require a fresh dispatch')
        elif control == 'terminal':
            store.advance_decision(task_id, 1, dict(action=dict(type='reject'), evidence_ids=sorted(signatures['inspect'])))
        before = plan_get(store, task_id)
        pins = {node['node_id']: node.get('final_contract') for node in before['nodes']}

    # Guard both execs in the documented launch and allow only in-process recovery.
    (tmp_path / 'sitecustomize.py').write_text(
        'import os, sys\n'
        'def deny_external_work(event, args):\n'
        '    if event in {"socket.connect", "socket.getaddrinfo", "subprocess.Popen"}:\n'
        '        print(f"Unexpected external work: {event}", file=sys.stderr, flush=True)\n'
        '        os._exit(86)\n'
        'sys.addaudithook(deny_external_work)\n')
    command = [sys.executable, '-m', 'jiuwenswarm.factory.operator_entrypoint',
               'launch', 'bluezone-worker', '--', '--home', str(home), action, task_id]
    if action == 'resume':
        command.append('Continue recovery')
    if control == 'no-run':
        command.append('--no-run')
    if control != 'no-grant':
        command += ['--grant', 'process.exec']
    env = dict(HOME=str(tmp_path), PATH=os.defpath, PYTHONPATH=str(tmp_path), PYTHONDONTWRITEBYTECODE='1',
               JIUWENSWARM_DATA_DIR=str(tmp_path / 'data'), JOBQ_DIR=str(tmp_path / 'jobq'))
    with (home / 'controller.lock').open('a') as lock:
        if control == 'locked':
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        result = subprocess.run(command, env=env, capture_output=True, text=True, timeout=30)

    with Store(home) as store:
        after = plan_get(store, task_id)
        assert {node['node_id'] for node in after['nodes'] if node['state'] == 'done'} == set(closed), result.stderr
        assert {node['node_id']: node.get('final_contract') for node in after['nodes']} == pins
        assert after['rev'] == before['rev'] + len(closed)
        for key in closed:
            assert signatures[key].issubset(graph_node(store, task_id, key)['evidence_ids'])
        run = Controller(store=store).status(task_id)
        assert run['budget_used']['turns'] == 0
        assert not list(home.glob('sessions/*.jsonl'))
        if control in {'paused', 'no-run', 'no-grant', 'locked'}:
            assert bool(run_pause.current(store, task_id)) == (action == 'run' or control in {'no-grant', 'locked'})
        if control == 'locked':
            assert 'A controller is already running' in result.stderr
        if exit_code == 69:
            assert run['outcome'] == 'paused'
            assert 'checker model_missing' in result.stderr
            assert 'node-verifier model_missing' in result.stderr
        elif control == 'terminal':
            assert run['outcome'] == 'reject'
    assert result.returncode == exit_code, result.stderr


def test_verified_completion_rolls_back_and_respects_busy_hold_and_pause(tmp_path, monkeypatch):
    from jiuwenswarm.factory import run_pause
    from jiuwenswarm.factory.store import PersistenceFailed, ScopeDenied

    key, task_id = 'inspect', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [key, 'peer'])
        constraints = store.get_task(task_id)['constraints']
        constraints['parallel']['exclusive'] = {key: ['builder'], 'peer': ['builder']}
        store._db.execute('UPDATE tasks SET constraints=? WHERE task_id=?', (json.dumps(constraints), task_id))
        assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
        checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))
        evidence = store.append_observation(task_id, dict(values=dict(node_id=key)))
        for selector in ('cc:' + CC, 'node'):
            assert decide(checks, task_id, key, selector, evidence['obs_id'])['passed']
        assert scheduler_actions.complete_verified_node(store, task_id, busy={key}) is None
        assert scheduler_actions.complete_verified_node(store, task_id, busy={'peer'}) is None
        job = store.create_attempt(task_id, dict(kind='build', idem_key='unfinished', fingerprint='fixture',
                                                 request=dict(node_id=key)))
        assert scheduler_actions.complete_verified_node(store, task_id) is None
        store.transition_attempt(task_id, job['attempt_id'], 'cancelled')
        operator_patch(store, task_id, 'hold', key, 'Inspect candidate before closure')
        assert scheduler_actions.complete_verified_node(store, task_id) is None
        operator_patch(store, task_id, 'release', key, 'Continue')
        run_pause.pause(store, task_id, 'Provider needs attention', by='operator')
        assert scheduler_actions.complete_verified_node(store, task_id) is None
        run_pause.resume(store, task_id, 'Continue', by='operator')
        before = plan_get(store, task_id)
        with monkeypatch.context() as governed:
            governed.setenv('FACTORY_STEP', '1')
            assert scheduler_actions.complete_verified_node(store, task_id) is None

            def denied(*_):
                raise ScopeDenied('Resource approval is missing')

            governed.setattr('jiuwenswarm.factory.taskgraph.dispatch_precondition', denied)
            assert scheduler_actions.complete_verified_node(store, task_id, stepped={key}) is None
        assert plan_get(store, task_id) == before

        def interrupt(stage):
            assert stage == 'before_commit'
            raise RuntimeError('interrupted before closure commit')

        store.fault = interrupt
        with pytest.raises(PersistenceFailed):
            scheduler_actions.complete_verified_node(store, task_id)
        assert plan_get(store, task_id) == before
        store.fault = None
        assert scheduler_actions.complete_verified_node(store, task_id) == key
        assert scheduler_actions.complete_verified_node(store, task_id) is None
        assert plan_get(store, task_id)['rev'] == before['rev'] + 1


def test_verified_completion_skips_stale_closure_and_continues_with_sibling(tmp_path, monkeypatch):
    from jiuwenswarm.factory import node_check

    stale, peer, task_id = 'inspect', 'peer', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [stale, peer])
        checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))
        for key in (stale, peer):
            assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
            evidence = store.append_observation(task_id, dict(values=dict(node_id=key)))
            for selector in ('cc:' + CC, 'node'):
                assert decide(checks, task_id, key, selector, evidence['obs_id'])['passed']

        original = node_check._candidate_problem

        def closure_problem(host, task, node, check):
            if node['node_id'] == stale:
                return 'The lab request is not the current request for this delivery final and dispatch'
            return original(host, task, node, check)

        monkeypatch.setattr(node_check, '_candidate_problem', closure_problem)
        assert node_check.node_verdict(store, task_id, graph_node(store, task_id, stale))['passed']
        before = plan_get(store, task_id)['rev']
        assert scheduler_actions.complete_verified_node(store, task_id) == peer
        assert graph_node(store, task_id, stale)['state'] != 'done'
        assert graph_node(store, task_id, peer)['state'] == 'done'
        assert plan_get(store, task_id)['rev'] == before + 1
        assert scheduler_actions.complete_verified_node(store, task_id) is None
        assert plan_get(store, task_id)['rev'] == before + 1


def test_verified_completion_does_not_reuse_a_pass_after_a_new_rejection(tmp_path):
    key, task_id = 'inspect', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [key])
        assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
        reviewer = ScriptedReview(fail_capsule=0, fail_node=False)
        checks = NodeChecks(store, reviewer=reviewer)
        evidence = store.append_observation(task_id, dict(values=dict(node_id=key, version=1)))
        assert decide(checks, task_id, key, 'cc:' + CC, evidence['obs_id'])['passed']
        assert decide(checks, task_id, key, 'node', evidence['obs_id'])['passed']
        evidence = store.append_observation(task_id, dict(values=dict(node_id=key, version=2)))
        reviewer.capsule_failures = 1
        assert not decide(checks, task_id, key, 'cc:' + CC, evidence['obs_id'])['passed']
        before = plan_get(store, task_id)
        assert scheduler_actions.complete_verified_node(store, task_id) is None
        assert plan_get(store, task_id) == before
        assert scheduler_actions.fix_progress(store, task_id, graph_node(store, task_id, key),
                                              proposal(key, 'final'))['findings']


@pytest.mark.parametrize('parallel', [1, 2], ids=['serial', 'parallel'])
def test_transport_failure_after_work_retries_in_fresh_session(tmp_path, parallel):
    key, task_id = 'inspect', 'recover'
    with Store(tmp_path / 'home') as store:
        write_task(store, tmp_path, task_id, [key], parallel=parallel)
        store._db.execute('UPDATE tasks SET budget=? WHERE task_id=?',
                          (json.dumps(dict(max_turns=2, wall_clock_s=600)), task_id))
        assert scheduler.finalize(store, task_id, key, proposal(key, 'final'), 'Inspect')['admitted']
        operator_patch(store, task_id, 'hold', 'deliver', 'Delivery needs operator approval')
        sessions = []

        async def actor(request):
            query = json.loads(request.params['query'])
            assert query['node_id'] == key and query['instructions']
            sessions.append(request.session_id)
            evidence = store.append_observation(task_id, dict(values=dict(node_id=key, turn=len(sessions))))
            if len(sessions) == 1:
                yield dict(event_type='chat.delta', content='Recorded evidence')
                yield dict(event_type='chat.error', code='TURN_FAILED')
                return
            checks = NodeChecks(store, reviewer=ScriptedReview(fail_capsule=0, fail_node=False))
            for selector in ('cc:' + CC, 'node'):
                assert decide(checks, task_id, key, selector, evidence['obs_id'])['passed']
            yield dict(event_type='chat.final')

        status = asyncio.run(Controller(store=store, grants=['process.exec'], facade=actor).run(task_id))
        assert len(sessions) == 2 and sessions[0] != sessions[1]
        assert status['budget_used']['turns'] == 2
        assert graph_node(store, task_id, key)['state'] == 'done'
