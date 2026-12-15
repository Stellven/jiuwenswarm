"""Offline Scheduler regression through DeepAgent, the OpenAI SDK and MCP stdio."""
import asyncio
import json
from pathlib import Path
import sys

import httpx
import pytest
from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse

from jiuwenswarm.factory import scheduler_agent
from test_node_finalize import planned  # noqa: F401 - shared pytest fixture

MODEL = 'offline-scheduler-fixture'
NATIVE_STOP = 'Max iterations reached without completion'


@pytest.mark.parametrize('admit', [False, True])
def test_finalize_exhaustion_preserves_admission_and_vetoes_same_input(planned, admit):
    from jiuwenswarm.factory import run_pause, scheduler
    from jiuwenswarm.factory.controller import Controller
    from test_node_finalize import good_final

    calls = []

    def runner(home, task_id, node_id, attempt, *, turn, **kwargs):
        calls.append(attempt)
        if admit:
            assert scheduler.finalize(planned, task_id, node_id, good_final(), 'Bind the fixture', turn=turn)['admitted']
        return 80

    Controller(store=planned, scheduler=runner)._run_scheduler_node('pf', {}, 'integrate')
    [ended] = scheduler.turn_outcomes(planned, 'pf', 'integrate')
    if admit:
        assert ended['outcome'] == 'admitted'
        assert not run_pause.current(planned, 'pf')
    else:
        assert ended['outcome'] == 'iteration_exhausted'
        assert run_pause.resume(planned, 'pf', 'Resume the same brief')
        Controller(store=planned, scheduler=runner)._run_scheduler_node('pf', {}, 'integrate')
        assert run_pause.current(planned, 'pf')['scheduler_turn'] == ended['turn_id']
    assert calls == [1]


@pytest.mark.parametrize('scenario', ['exhaustion', 'answer-with-native-text', 'receipt-with-native-text',
                                     'transport', 'deadline'])
def test_native_scheduler_iteration_edge(tmp_path, monkeypatch, scenario):
    calls = []
    receipt_id = None
    app = FastAPI()

    @app.post('/v1/chat/completions')
    async def completions(request: Request):
        nonlocal receipt_id
        body = await request.json()
        calls.append(body)
        if scenario == 'deadline':
            await asyncio.sleep(30)
        if scenario == 'transport':
            return JSONResponse({'error': {'message': 'Fixture disconnect'}}, status_code=502)
        i = len(calls)
        text = NATIVE_STOP
        if scenario == 'answer-with-native-text' or (scenario == 'receipt-with-native-text' and i == 2):
            choice = dict(finish_reason='stop', message=dict(role='assistant', content=text))
        else:
            if i == 1:
                name, args = 'lookup_fixture', {}
            else:
                if receipt_id is None:
                    receipt_id = json.loads(body['messages'][-1]['content'])['receipt_id']
                name, args = 'cc_read_receipt', dict(receipt_id=receipt_id, offset=(i - 2) * 200, limit=1200)
            choice = dict(finish_reason='tool_calls', message=dict(role='assistant', tool_calls=[
                dict(id=f'fixture-{i}', type='function', function=dict(name=name, arguments=json.dumps(args)))]))
        return dict(id=f'completion-{i}', model=MODEL, created=0, object='chat.completion',
                    choices=[dict(choice, index=0)])

    transport = httpx.ASGITransport(app=app)
    monkeypatch.setattr(httpx.AsyncClient, '_transport_for_url', lambda *_: transport)
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:5175/v1')
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', MODEL)
    monkeypatch.setenv('FACTORY_TRANSPORT_MAX_RETRIES', '2' if scenario == 'transport' else '0')
    monkeypatch.setenv('FACTORY_TRANSPORT_RETRY_BASE_SEC', '0')
    mcp = tmp_path / 'mcp.toml'
    peer = tmp_path / 'mcp_fixture.py'
    peer.write_text(
        'from mcp.server.fastmcp import FastMCP\n'
        'server = FastMCP("offline-scheduler")\n'
        '@server.tool()\n'
        'def lookup_fixture() -> dict:\n'
        f'    return {{"content": {NATIVE_STOP!r} * 400}}\n'
        'server.run(transport="stdio")\n')
    mcp.write_text('[mcp_servers.cc]\ncommand = ' + json.dumps(sys.executable)
                   + '\nargs = ' + json.dumps([str(peer)])
                   + '\nenv_vars = ["PYTHONPATH", "TMPDIR", "TMP", "TEMP"]'
                   + '\n[mcp_servers.cc.env]\nFACTORY_WORKSPACE = ' + json.dumps(str(tmp_path))
                   + '\nFACTORY_RECEIPT_DIR = ' + json.dumps(str(tmp_path / 'receipts')) + '\n')
    monkeypatch.setattr(scheduler_agent, 'configure', lambda *_: mcp)
    code = scheduler_agent.main(['--home', str(tmp_path), '--task', 'offline', '--node', 'inspect',
                                 '--mode', 'revise', '--check', 'fixture-check',
                                 '--timeout', '2' if scenario == 'deadline' else '30'])

    log = tmp_path / 'sessions' / 'offline.scheduler.jsonl'
    events = [json.loads(line) for line in log.read_text().splitlines()]
    results = [row for row in events if row.get('event_type') == 'chat.tool_result']
    if scenario == 'exhaustion':
        assert len(calls) == len(results) == 24
        assert len([row for row in results if row['tool_name'] == 'cc.cc_read_receipt']) == 23
        assert all(len(message['content'].encode()) <= 8192 for body in calls
                   for message in body['messages'] if message['role'] == 'tool')
        assert list((tmp_path / 'receipts').glob('*/*.json'))
        assert code == 80
        [error] = [row for row in events if row.get('event_type') == 'chat.error']
        assert error['code'] == 'iteration_exhausted'
    elif scenario == 'transport':
        assert code == 75 and len(calls) == 3 and not results
        [error] = [row for row in events if row.get('event_type') == 'chat.error']
        assert error['code'] == 'transient_transport'
    elif scenario == 'deadline':
        assert code == 124 and len(calls) == 1 and not results
        assert not any(row.get('code') == 'iteration_exhausted' for row in events)
    else:
        assert code == 0
        assert len(results) == (scenario == 'receipt-with-native-text')
        assert not any(row.get('event_type') == 'chat.error' for row in events)


@pytest.fixture
def case():
    return 'transport'


@pytest.fixture
def source_failure(store, tmp_path, case, monkeypatch):
    from jiuwenswarm.factory import final_binding, node_contract, node_finalize, scheduler, scheduler_actions, taskgraph
    from jiuwenswarm.factory.node_check import NodeChecks
    from jiuwenswarm.factory.source_check_evidence import CC
    from test_node_contracts import write_contract
    from test_node_kit_fixtures import RoleReviewer

    monkeypatch.setenv('FACTORY_HOME', str(store.home))
    task_id, key = 'source-repair', 'inspect'
    node = dict(node_id=key, kind='inspect', stage='preliminary', objective='Establish the source map',
                hands_to='deliver', outputs=[dict(name='map', kind='evidence')],
                ccs=[dict(cc=CC, outputs=['map'], checker={'tools': []})], verifier={'review': True},
                node_limits={'fix_turns': 0 if case == 'fix-zero' else 1})
    deliver = dict(node_id='deliver', kind='deliver', stage='preliminary', objective='Deliver the result',
                   predecessors=[key], hands_to='lab_manager', outputs=[dict(name='request', kind='lab_request')],
                   ccs=[dict(cc='factory.evidence', outputs=['request'], checker={'tools': []})],
                   verifier={'review': True})
    contract = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[node, deliver]))
    from hashlib import sha256
    parallel = {'max_nodes': 2 if case in {'parallel', 'cold-parallel'} else 1}
    if case == 'node-cap':
        parallel['node_max_turns'] = 1
    owner = {'campaign_budget_owner': 'owner'} if case == 'owner-cap' else {}
    if owner:
        store.create_task(dict(task_id='owner', objective='Shared ceiling', budget={'max_turns': 1, 'wall_clock_s': 300}))
    cap = {'scheduler': {'max_node_attempts': 1}} if case in {'cold-parallel', 'submitted-cap'} else {}
    source = {}
    if case.startswith('cap-gen6'):
        from test_node_check import git

        checkout = store.home / 'agent-workspace' / 'source'
        checkout.mkdir(parents=True)
        (checkout / 'fixture.c').write_text('int index_a;\nint index_b;\n')
        git(checkout, 'init', '-q')
        git(checkout, 'add', 'fixture.c')
        git(checkout, 'commit', '-qm', 'Offline source fixture')
        source = dict(subpath='source', pre_integration_commit=git(checkout, 'rev-parse', 'HEAD'))
        cap = {'scheduler': {'max_node_attempts': 3}, 'local_commits': True}
    task = store.create_task(dict(task_id=task_id, objective=node['objective'], contract_id=contract,
                                 budget={'max_turns': 10, 'wall_clock_s': 300},
                                 constraints={'contract_sha256': sha256(Path(contract).read_bytes()).hexdigest(),
                                              'parallel': parallel, 'auto_finalize': False, **owner, **cap},
                                 allowed_effects=['process.exec', 'workspace.read', 'workspace.write']
                                 if source else ['process.exec'], **({'source': source} if source else {})))
    taskgraph.seed_plan(store, task)
    store.advance_decision(task_id, 0, {'hypothesis': 'Verify fixture references'})
    assert scheduler.finalize(store, task_id, key, node_finalize.draft_final(node), 'Bind source map')['admitted']
    reviewer = RoleReviewer()
    checks = NodeChecks(store, reviewer=reviewer)
    if case in {'check-refuted', 'other-review-error', 'submitted-cap'}:
        record = checks._record

        def record_other_failure(task_id, node_id, values, artifacts):
            return record(task_id, node_id, dict(values, decided_by='reviewer',
                          outcome='fail' if case in {'check-refuted', 'submitted-cap'} else 'error',
                          evidence_diagnostic='source_evidence_budget'), artifacts)

        monkeypatch.setattr(checks, '_record', record_other_failure)
    history = range(3) if case.startswith('cap-gen6') else range(1)
    for revision in history:
        binding = final_binding.freeze_binding(store, task_id, key)
        evidence = store.append_observation(task_id, dict(kind='source_map', values=dict(
            node_id=key, source_files=[dict(path='fixture.c', sha256='a' * 64, bounded_read_call_ids=['absent'])])))
        check = checks.start(
            task_id, key, 'cc:' + CC, candidates={'map': {'refs': {'evidence_ids': [evidence['obs_id']]}}},
            step_claim='Read the fixture source', background=False)
        if revision < len(history) - 1:
            turn = scheduler.issue_turn(store, task_id, key, 1, deadline_s=60, mode='revise', check_id=check['obs_id'])
            final = final_binding.require_final(store, task_id, key, purpose='fixture revision')['final']
            final['outputs'][0].setdefault('criteria', []).append(
                f'Locate retained source evidence for fixture case {revision}.')
            assert scheduler_actions.revise_final(store, task_id, key, final, 'Clarify evidence',
                                                 turn=turn['token'])['admitted']
            assert scheduler.close_turn(store, task_id, turn['turn_id'], 0)['outcome'] == 'revised'
    assert not reviewer.packets
    return task_id, key, binding, check


@pytest.mark.parametrize('case', ['repair', 'no-run-turns', 'check-refuted', 'other-review-error',
                                 'workbench-refusal', 'workbench-repair', 'workbench-corrected'])
def test_exhausted_revise_turn_has_one_durable_disposition(store, source_failure, case):
    from jiuwenswarm.factory import final_binding, run_pause, scheduler, scheduler_actions, taskgraph
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.source_check_evidence import CC

    task_id, key, binding, check = source_failure
    if case == 'check-refuted':
        item, = scheduler.next_work(store, task_id)['runnable']
        scheduler_actions.record_fix_turn(store, task_id, item, 1)
    invocations = []

    def runner(home, task_id, node_id, turn, attempt, check_id, **kwargs):
        invocations.append((node_id, attempt, check_id))
        if case.startswith('workbench-'):
            task = store.get_task(task_id)
            node = next(n for n in taskgraph.plan_get(store, task_id)['nodes'] if n['node_id'] == key)
            final, _ = scheduler.effective_contract(store, task_id, node, scheduler._contracts(store, task))
            final['outputs'][0]['criteria'] = ['Name the exact retained source receipt.']
            brief = dict(what_failed='Source evidence was not resolved', what_to_change='Cite the retained receipt',
                         evidence_ids=[check_id], cc_sections=[dict(cc=CC, path='CHECKER.md')])
            refusal = scheduler_actions.revise_final(store, task_id, key, final,
                'Clarify the source receipt', worker_brief=brief, turn=turn)
            assert not refusal['admitted'] and refusal['outcome'] == 'malformed'
            assert refusal['problems'] == [f'worker_brief: CHECKER.md is not an actor material of {CC}']
            if case == 'workbench-corrected':
                brief['cc_sections'][0]['path'] = 'METHOD.md'
                assert scheduler_actions.revise_final(store, task_id, key, final,
                    'Clarify the source receipt', worker_brief=brief, turn=turn)['admitted']
        return scheduler_agent.ITERATION_EXHAUSTED

    ctrl = Controller(store=store, scheduler=runner, grants=['process.exec'])
    state = {'turns': 10 if case in {'no-run-turns', 'workbench-refusal'} else 1}
    ctrl._run_scheduler_node(task_id, state, key, check['obs_id'])
    [ended] = scheduler.turn_outcomes(store, task_id, key)
    assert invocations == [(key, 1, check['obs_id'])]
    assert scheduler.close_turn(store, task_id, ended['turn_id'], 1)['obs_id'] == ended['obs_id']
    if case == 'workbench-corrected':
        assert ended['outcome'] == 'revised' and ended['proposals'] == 3 and ended['refusals'] == 1
        assert ended['proposal_digest'] != binding['final_digest']
        assert not run_pause.current(store, task_id)
        return
    assert ended['outcome'] == ended['failure_classification'] == 'iteration_exhausted'
    assert ended['check_id'] == check['obs_id']
    assert final_binding.frozen_binding(store, task_id, key) == binding
    if case.startswith('workbench-'):
        refusal = store.read(task_id, ended['refusal_id'])
        assert refusal['kind'] == scheduler.REFUSAL_KIND
        assert refusal['values']['turn_id'] == ended['turn_id']
        assert refusal['values']['failed_check'] == check['obs_id']
        assert ended['refusal_outcome'] == 'malformed'
        assert ended['problems'] == refusal['values']['problems']
    if case in {'repair', 'workbench-repair'}:
        assert not run_pause.current(store, task_id)
        item, = scheduler.next_work(store, task_id)['runnable']
        assert item['final_contract'] == binding['final_digest']
        taskgraph.dispatch_precondition(store, task_id, key)
        repair, = item['capsule_repairs']['findings']
        assert repair['evidence_ids'] == [check['obs_id'], check['source_checker_audit']['artifact_id']]
        assert scheduler_actions.failures(store, task_id) == []
        assert ctrl._reserve_source_preflight(store.get_task(task_id), state, item)
        ctrl._revise_failed(task_id, {'turns': 2})
    pause = run_pause.current(store, task_id)
    assert pause['failure_classification'] == 'iteration_exhausted'
    assert pause['scheduler_turn'] == ended['turn_id']
    assert check['obs_id'] in pause['reason']
    if case.startswith('workbench-'):
        assert ended['problems'][0] in pause['reason']
    assert run_pause.resume(store, task_id, 'Recheck the unchanged fixture')
    ctrl._revise_failed(task_id, {})
    assert len(invocations) == len(scheduler.turn_outcomes(store, task_id, key)) == 1
    assert run_pause.current(store, task_id)['failure_classification'] == 'iteration_exhausted'


def test_exhaustion_with_owner_refusal_does_not_escalate_to_actor(store, source_failure, monkeypatch):
    from jiuwenswarm.factory import final_binding, run_pause, scheduler, scheduler_actions, taskgraph

    task_id, key, binding, check = source_failure
    turn = scheduler.issue_turn(store, task_id, key, 1, deadline_s=600, mode='revise', check_id=check['obs_id'])
    task = store.get_task(task_id)
    node = next(n for n in taskgraph.plan_get(store, task_id)['nodes'] if n['node_id'] == key)
    final, _ = scheduler.effective_contract(store, task_id, node, scheduler._contracts(store, task))
    final['outputs'][0]['criteria'] = ['Name the exact retained source receipt.']
    with monkeypatch.context() as patch:
        patch.setattr(scheduler_actions, 'max_attempts', lambda _: 1)
        refusal = scheduler_actions.revise_final(store, task_id, key, final, 'Clarify evidence', turn=turn['token'])
    assert not refusal['admitted'] and refusal['outcome'] == 'owner_decision_needed'
    # A later malformed proposal cannot erase the earlier owner decision.
    assert scheduler_actions.revise_final(store, task_id, key, {}, 'Clarify evidence',
                                         turn=turn['token'])['outcome'] == 'malformed'

    ended = scheduler.close_turn(store, task_id, turn['turn_id'], scheduler_agent.ITERATION_EXHAUSTED,
                                 preflight_blocked=lambda *_: None)
    assert ended['outcome'] == ended['failure_classification'] == 'iteration_exhausted'
    assert ended['refusals'] == 2 and ended['refusal_outcome'] == 'owner_decision_needed'
    assert ended['problems'] == refusal['problems'] and 'actor_repair' not in ended
    assert final_binding.frozen_binding(store, task_id, key) == binding
    assert scheduler.exhausted_turn(store, task_id, key, check['obs_id']) == ended
    assert 'owner decision' in run_pause.current(store, task_id)['reason']
    assert ended['problems'][0] in run_pause.current(store, task_id)['reason']


@pytest.mark.parametrize('case', ['serial', 'parallel'])
async def test_controller_dispatches_one_same_contract_actor_repair(store, source_failure):
    from jiuwenswarm.factory import final_binding, scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller

    task_id, key, binding, check = source_failure
    received = []

    async def actor(request):
        query = json.loads(request.params['query'])
        received.append(query)
        yield {'event_type': 'chat.final', 'content': 'Fixture finished without new evidence'}

    controller = Controller(store=store, scheduler=lambda *_args, **_kwargs: 80, facade=actor,
                            grants=['process.exec'])
    controller._run_scheduler_node(task_id, controller._load(task_id), key, check['obs_id'])
    result = await controller.run(task_id)
    [query] = received
    assert query['node_id'] == key
    assert query['node']['final_contract'] == binding['final_digest']
    [finding] = query['node']['capsule_repairs']['findings']
    assert finding['obs_id'] == check['obs_id'] and finding['binding'] == binding['digest']
    assert final_binding.frozen_binding(store, task_id, key) == binding
    [ended] = scheduler.turn_outcomes(store, task_id, key)
    [fix] = scheduler_actions._records(store, task_id, scheduler_actions.FIX_TURN_KIND)
    assert fix[1]['signoffs'] == [check['obs_id']]
    assert result['outcome'] == 'paused' and result['budget_used']['turns'] == 1
    assert result['paused']['failure_classification'] == 'iteration_exhausted'
    assert result['paused']['scheduler_turn'] == ended['turn_id']


@pytest.mark.parametrize(('code', 'outcome'), [
    (75, 'transient_transport'), (124, 'malformed'),
    (80, 'host_error'),
])
def test_revision_runner_failures_keep_existing_precedence(store, source_failure, code, outcome, monkeypatch):
    from jiuwenswarm.factory import node_finalize, run_pause, scheduler, scheduler_actions
    from jiuwenswarm.factory.controller import Controller

    task_id, key, _, check = source_failure

    def runner(home, task_id, node_id, turn, **kwargs):
        result = scheduler_actions.revise_final(store, task_id, node_id, {}, 'Malformed final', turn=turn)
        assert result['outcome'] == 'malformed'
        if outcome == 'host_error':
            def crash(final):
                raise RuntimeError('Fixture host validation crashed')

            monkeypatch.setattr(node_finalize, 'shape_problems', crash)
            result = scheduler_actions.revise_final(store, task_id, node_id, {}, 'Host crash', turn=turn)
            assert result['outcome'] == 'host_error'
        return code

    ctrl = Controller(store=store, scheduler=runner)
    issued = scheduler.issue_turn(store, task_id, key, 1, deadline_s=600, mode='revise', check_id=check['obs_id'])
    rc = runner(store.home, task_id, key, issued['token'])
    ctrl._end_scheduler_turn(task_id, {'turns': 0}, key, issued['turn_id'], rc, None)
    [ended] = scheduler.turn_outcomes(store, task_id, key)
    assert ended['outcome'] == outcome
    assert 'actor_repair' not in ended
    pause = run_pause.current(store, task_id)
    if outcome == 'host_error':
        assert 'Fixture host validation crashed' in pause['reason']
    else:
        assert pause is None
