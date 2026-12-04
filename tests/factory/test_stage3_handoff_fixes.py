"""Stage 3 hand-off, after review of PR #19.

- A planning run pasted as one JSON object is proven again with TLC and starts a rehearsal; a bare graph is refused
  naming what is missing; a tampered proof claim is refused.
- The planner writes preliminary node contracts with judges and the proof's parallel bounds; the hand-off checks
  them and adds nothing.
- Preview checks the planner's contract with its eligible capsules bound, without admitting it.
- Without the scheduler agent, finalize and first start return HTTP 503, and the agent's turn returns at once.
- The cross-site guard: same origin, a trusted reverse proxy, or (no Origin) this machine only.
- A short commit is pinned to the full commit it resolves to when the owned checkout is set up.

Needs Java 11+ and FACTORY_TLA2TOOLS (the planner's TLC check), like test_e2e_factory_pipeline.py."""
import asyncio
import hashlib
import json
from pathlib import Path
import shutil
import subprocess
from threading import Event
from types import SimpleNamespace

from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
import pytest

from jiuwenswarm.factory import ai_planner, requirements as req, scheduler, scheduler_agent, scheduler_handoff, tla_check
from jiuwenswarm.factory.controller import Controller
from jiuwenswarm.gateway.channel_manager.web import factory_scheduler_http as http

from test_e2e_factory_pipeline import MUSE_CONTRACT, MUSE_DECOUPLED_IR


def _tlc_ready():
    try:
        tla_check.tools()
        return True
    except tla_check.TlaUnavailable:
        return False


needs_tlc = pytest.mark.skipif(not _tlc_ready(), reason='the planner needs Java 11+ and FACTORY_TLA2TOOLS')


@pytest.fixture(scope='module')
def plan_dir(tmp_path_factory):
    if not _tlc_ready():
        pytest.skip('the planner needs Java 11+ and FACTORY_TLA2TOOLS')

    async def invoke(_prompt, _system):
        return {'text': json.dumps(MUSE_DECOUPLED_IR)}

    directory = tmp_path_factory.mktemp('plan')
    status = asyncio.run(ai_planner.synthesize(req.load(MUSE_CONTRACT), directory, invoke=invoke))
    assert status['state'] == 'succeeded', status
    return directory


def bundle(plan_dir):
    return {name: json.loads((plan_dir / f'{name}.json').read_text(encoding='utf-8'))
            for name in ('graph', 'contract', 'plan', 'task')}


def copy_run(plan_dir, target, **task_changes):
    """A copy of the planning run directory with task.json changed (a stored run, not a paste)."""
    shutil.copytree(plan_dir, target)
    task = json.loads((target / 'task.json').read_text(encoding='utf-8'))
    for key, value in task_changes.items():
        task[key] = value
    (target / 'task.json').write_text(json.dumps(task), encoding='utf-8')
    return target / 'graph.json'


def test_the_planner_writes_preliminary_contracts_with_judges_and_the_proofs_bounds(plan_dir):
    from jiuwenswarm.factory import node_contract
    contract = json.loads((plan_dir / 'contract.json').read_text(encoding='utf-8'))
    nodes = node_contract.from_contract(contract)['nodes']
    assert all(n['stage'] == 'preliminary' for n in nodes)
    assert all(any(s['at'] == 'ccs' for s in n['slots']) for n in nodes)
    assert all(n['work']['eligible_ccs'] for n in nodes if n['kind'] in ('inspect', 'integrate'))
    assert [p for n in nodes for p in node_contract.obligation_problems(n)] == []  # every judged output has a judge
    proven = json.loads((plan_dir / 'graph.json').read_text(encoding='utf-8'))['execution_model']
    parallel = json.loads((plan_dir / 'task.json').read_text(encoding='utf-8'))['constraints']['parallel']
    assert parallel == dict(max_parallel=proven['max_parallel'], exclusive=proven['exclusive'])


def test_a_pasted_planning_run_is_proven_again_and_starts_a_rehearsal(plan_dir, tmp_path):
    started = scheduler_handoff.ingest_graph_for_scheduler(bundle(plan_dir), tmp_path / 'home')
    assert 'inspect_engine' in [n['node_id'] for n in started['next_work']['to_finalize']]
    assert (tmp_path / 'home' / 'planner_upload' / 'tlc').is_dir()  # TLC ran here on the pasted contract
    with pytest.raises(ValueError, match='rehearsal only'):
        scheduler_handoff.ingest_graph_for_scheduler(bundle(plan_dir), tmp_path / 'live', mode='live')
    with pytest.raises(ValueError, match='missing contract.json, plan.json, task.json'):
        scheduler_handoff.ingest_graph_for_scheduler(bundle(plan_dir)['graph'], tmp_path / 'bare')
    partial = bundle(plan_dir)
    del partial['task']
    with pytest.raises(ValueError, match='missing task.json'):
        scheduler_handoff.ingest_graph_for_scheduler(partial, tmp_path / 'partial')
    lying = bundle(plan_dir)  # claims an exclusive map the contract does not imply; task.json agrees with the claim
    lying['graph']['execution_model']['exclusive'] = {k: [] for k in lying['graph']['execution_model']['exclusive']}
    lying['task']['constraints']['parallel']['exclusive'] = lying['graph']['execution_model']['exclusive']
    with pytest.raises(ValueError, match='not what TLC derives'):
        scheduler_handoff.ingest_graph_for_scheduler(lying, tmp_path / 'lying')


def test_the_hand_off_refuses_parallel_bounds_beyond_the_proof(plan_dir, tmp_path):
    task = json.loads((plan_dir / 'task.json').read_text(encoding='utf-8'))
    proven = task['constraints']['parallel']['max_parallel']
    wide = dict(task['constraints'], parallel=dict(task['constraints']['parallel'], max_nodes=proven + 1))
    with pytest.raises(ValueError, match=f'the proof covers at most {proven}'):
        scheduler_handoff.ingest_graph_for_scheduler(copy_run(plan_dir, tmp_path / 'wide', constraints=wide),
                                                     tmp_path / 'h1')
    other = dict(task['constraints'], parallel=dict(task['constraints']['parallel'], exclusive={}))
    with pytest.raises(ValueError, match='exclusive differs'):
        scheduler_handoff.ingest_graph_for_scheduler(copy_run(plan_dir, tmp_path / 'other', constraints=other),
                                                     tmp_path / 'h2')


def test_a_planner_contract_that_is_not_preliminary_is_refused_not_patched(plan_dir, tmp_path):
    from jiuwenswarm.factory import node_contract
    run = tmp_path / 'final'
    copy_run(plan_dir, run)
    contract = json.loads((run / 'contract.json').read_text(encoding='utf-8'))
    node = contract['extensions'][node_contract.EXTENSION]['nodes'][0]
    node.pop('stage')
    node.pop('slots')
    node['ccs'] = [dict(cc=node['work']['eligible_ccs'][0],
                        outputs=[output['name'] for output in node['outputs']], checker=dict(tools=[]))]
    (run / 'contract.json').write_text(json.dumps(contract), encoding='utf-8')
    with pytest.raises(ValueError, match='a planned node contract is'):
        scheduler_handoff.ingest_graph_for_scheduler(run / 'graph.json', tmp_path / 'home')


def test_a_live_run_takes_a_commit_hash_but_not_a_moving_ref(plan_dir, tmp_path):
    task = json.loads((plan_dir / 'task.json').read_text(encoding='utf-8'))
    for revision, ok in (('9048bad', True), ('9048bad8d6e3a0f9f1726e238e451181c7e02613', True), ('HEAD', False)):
        source = dict(task.get('source') or {}, subpath='src', pre_integration_commit=revision)
        graph = copy_run(plan_dir, tmp_path / f'run-{revision}', source=source)
        if ok:
            record_file = graph.with_name('plan-record.json')
            record = json.loads(record_file.read_bytes())
            record['outputs']['task.json'] = hashlib.sha256(graph.with_name('task.json').read_bytes()).hexdigest()
            record_file.write_text(json.dumps(record), encoding='utf-8')
            scheduler_handoff.ingest_graph_for_scheduler(graph, tmp_path / revision, mode='live')
        else:
            with pytest.raises(ValueError, match='not a commit'):
                scheduler_handoff.ingest_graph_for_scheduler(graph, tmp_path / revision, mode='live')


def test_live_intake_binds_the_accepted_graph_to_the_final_and_run_record(plan_dir, tmp_path):
    from jiuwenswarm.factory import node_finalize, run_record

    changed = tmp_path / 'changed'
    shutil.copytree(plan_dir, changed)
    graph = changed / 'graph.json'
    graph.write_bytes(graph.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='graph.json digest differs'):
        scheduler_handoff.ingest_graph_for_scheduler(graph, tmp_path / 'refused', mode='live')
    with pytest.raises(ValueError, match='planner run ID differs'):
        scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', tmp_path / 'refused',
                                                     mode='live', source_plan_id='different-plan')

    home = tmp_path / 'home'
    intake = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', home, mode='live')
    node_id = 'inspect_engine'
    with Controller(home).store as store:
        brief = scheduler.finalize_brief(store, intake['task_id'], node_id)
        final = node_finalize.draft_final(brief['preliminary'])
        cc = 'factory.engine_inspector'
        final['ccs'] = [dict(cc=cc, outputs=[o['name'] for o in final['outputs']], checker=dict(tools=[]))]
        result = scheduler.finalize(store, intake['task_id'], node_id, final, 'Bind the inspector.', by='operator')
        assert result['admitted'], result
        record = run_record.run_record(store, intake['task_id'])
        provenance = record['task']['planner_handoff']
        final_record = next(n['finals'][0] for n in record['nodes'] if n['node_id'] == node_id)
        assert intake['planner_handoff_receipt'] == provenance['receipt'] == final_record['planner_handoff_receipt']
        assert provenance['run_id'] == intake['run_id']
        assert provenance['outputs']['graph.json'] == hashlib.sha256((plan_dir / 'graph.json').read_bytes()).hexdigest()
        assert provenance['plan_record_sha256'] == hashlib.sha256((plan_dir / 'plan-record.json').read_bytes()).hexdigest()
        assert (home / 'planner_handoff/graph.json').read_bytes() == (plan_dir / 'graph.json').read_bytes()


def test_the_owned_checkout_pins_a_short_commit_to_the_full_one(tmp_path):
    checkout = tmp_path / 'agent-workspace' / 'src'
    checkout.mkdir(parents=True)
    git = lambda *a: subprocess.run(['git', '-C', str(checkout), *a], check=True, capture_output=True, text=True)
    git('init', '-q')
    (checkout / 'a.txt').write_text('a\n')
    git('add', '-A')
    git('-c', 'user.name=t', '-c', 'user.email=t@t', 'commit', '-q', '-m', 'base')
    full = git('rev-parse', 'HEAD').stdout.strip()
    controller = Controller(tmp_path)
    try:
        source = dict(subpath='src', pre_integration_commit=full[:9])
        controller._init_owned_source(source)
        assert source['pre_integration_commit'] == full
        for wrong in ('HEAD', '0' * 9):
            with pytest.raises(ValueError, match='differs from task'):
                controller._init_owned_source(dict(subpath='src', pre_integration_commit=wrong))
    finally:
        controller.store.close()


def test_preview_checks_the_planner_contract_and_admits_nothing(plan_dir, tmp_path):
    started = scheduler_handoff.ingest_graph_for_scheduler(plan_dir / 'graph.json', tmp_path / 'home')
    task_id = started['task_id']
    shown = scheduler_handoff.finalize_node(tmp_path / 'home', task_id, node_id='inspect_engine', preview_only=True)
    assert shown['validated'] is True and shown['admitted'] is False, shown.get('problems')
    assert shown['proposal']['ccs']
    assert shown['proposal']['verifier'] == shown['preliminary']['verifier']
    assert shown['preliminary']['ccs'] == []
    with Controller(tmp_path / 'home').store as store:
        assert scheduler.recorded_finals(store, task_id) == []
        assert 'inspect_engine' in [n['node_id'] for n in scheduler.next_work(store, task_id)['to_finalize']]


def test_without_the_scheduler_agent_finalize_and_start_fail_at_once(plan_dir, tmp_path, monkeypatch):
    problem = 'FACTORY_SCHEDULER_MODEL is required'
    monkeypatch.setattr(scheduler_agent, 'unavailable', lambda home, task_id=None: [problem])
    app = FastAPI()
    service = http.attach_scheduler_routes(app, http.FactorySchedulerService(root=tmp_path / 'sched',
                                                                             planner_root=tmp_path / 'planner'))
    origin = {'Origin': 'http://testserver'}
    with TestClient(app) as client:
        made = client.post('/api/factory/scheduler/init', json={'graph_json': bundle(plan_dir)}, headers=origin)
        assert made.status_code == 201, made.text
        run_id = made.json()['run_id']
        refused = client.post(f'/api/factory/scheduler/runs/{run_id}/finalize', json={'node_id': 'inspect_engine'},
                              headers=origin)
        assert refused.status_code == 503
        assert refused.json()['detail']['problems'] == [problem]
        assert client.post(f'/api/factory/scheduler/runs/{run_id}/start', headers=origin).status_code == 503
        preview = client.post(f'/api/factory/scheduler/runs/{run_id}/finalize',
                              json={'node_id': 'inspect_engine', 'preview_only': True}, headers=origin)
        assert preview.status_code == 200 and preview.json()['validated'] is True
        bare = client.post('/api/factory/scheduler/init', json={'graph_json': bundle(plan_dir)['graph']}, headers=origin)
        assert bare.status_code == 422
    assert service.scheduler_runner is None
    assert len(list((tmp_path / 'sched').iterdir())) == 1  # the refused hand-off left nothing behind
    # The agent's own entry point returns at once with its own exit code, which closes the turn as unavailable.
    assert scheduler_agent.run_subprocess(tmp_path, 'task', 'node') == scheduler_agent.UNAVAILABLE


def test_scheduler_agent_requires_its_native_model_api_settings(tmp_path, monkeypatch):
    monkeypatch.delenv('FACTORY_AGENT_OPENAI_BASE_URL', raising=False)
    monkeypatch.delenv('FACTORY_SCHEDULER_MODEL', raising=False)
    monkeypatch.delenv('FACTORY_AGENT_API_KEY', raising=False)
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-model')
    found = scheduler_agent.unavailable(tmp_path)
    assert any('FACTORY_AGENT_OPENAI_BASE_URL' in problem for problem in found)
    assert any('FACTORY_SCHEDULER_MODEL' in problem for problem in found)
    readiness = scheduler_handoff.scheduler_environment(tmp_path)
    assert not readiness['scheduler_available'] and readiness['scheduler_problems'] == found
    assert not readiness['codex_available'] and readiness['codex_problems'] == found
    assert scheduler_handoff.scheduler_environment(tmp_path, has_custom_runner=True)['scheduler_available']
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:8000/v1')
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'scheduler-model')
    assert scheduler_agent.unavailable(tmp_path) == []
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://[::1/v1')
    assert 'FACTORY_AGENT_OPENAI_BASE_URL' in scheduler_agent.unavailable(tmp_path)[0]


def test_scheduler_start_requires_the_actor_model(plan_dir, tmp_path, monkeypatch):
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'http://127.0.0.1:8000/v1')
    monkeypatch.setenv('FACTORY_SCHEDULER_MODEL', 'scheduler-model')
    monkeypatch.delenv('FACTORY_ACTOR_MODEL', raising=False)
    started = []

    async def run(controller, task_id):
        started.append(task_id)

    monkeypatch.setattr(Controller, 'run', run)
    app = FastAPI()
    service = http.attach_scheduler_routes(app, http.FactorySchedulerService(root=tmp_path / 'sched',
                                                                             planner_root=tmp_path / 'planner'))
    origin = {'Origin': 'http://testserver'}
    with TestClient(app) as client:
        made = client.post('/api/factory/scheduler/init', json={'graph_json': bundle(plan_dir)}, headers=origin)
        assert made.status_code == 201, made.text
        run_id = made.json()['run_id']
        stopped = client.post(f'/api/factory/scheduler/runs/{run_id}/start', headers=origin)
        assert stopped.status_code == 503
        assert 'worker' in stopped.json()['detail']['message']
        assert 'FACTORY_ACTOR_MODEL' in stopped.json()['detail']['problems'][0]
    assert not started and not service.active_controllers


def test_scheduler_resume_reaches_controller_without_model_api_configuration(plan_dir, tmp_path, monkeypatch):
    from jiuwenswarm.factory import node_worker

    monkeypatch.setattr(scheduler_agent, 'unavailable', lambda *_: ['FACTORY_SCHEDULER_MODEL is required'])
    monkeypatch.setattr(node_worker, 'worker_start_problem', lambda *_: 'FACTORY_ACTOR_MODEL is required')
    resumed = Event()
    tasks = []

    async def run(controller, task_id):
        tasks.append(task_id)
        resumed.set()

    monkeypatch.setattr(Controller, 'run', run)
    app = FastAPI()
    service = http.attach_scheduler_routes(app, http.FactorySchedulerService(root=tmp_path / 'sched',
                                                                             planner_root=tmp_path / 'planner'))
    origin = {'Origin': 'http://testserver'}
    with TestClient(app) as client:
        made = client.post('/api/factory/scheduler/init', json={'graph_json': bundle(plan_dir)}, headers=origin)
        assert made.status_code == 201, made.text
        run_id = made.json()['run_id']
        folder, tid, _ = service._resolve(run_id)
        controller = Controller(folder)
        try:
            controller._save(tid, controller._load(tid))
        finally:
            controller.store.close()
        response = client.post(f'/api/factory/scheduler/runs/{run_id}/start', headers=origin)
        assert response.status_code == 202, response.text
        assert resumed.wait(2) and tasks == [tid]


def test_worker_preflight_uses_its_native_model_configuration(tmp_path, monkeypatch):
    from jiuwenswarm.factory import node_worker

    monkeypatch.delenv('FACTORY_AGENT_OPENAI_BASE_URL', raising=False)
    monkeypatch.delenv('FACTORY_ACTOR_MODEL', raising=False)
    work = {'runnable': [{'node_id': 'inspect'}]}
    assert node_worker.worker_start_problem(tmp_path, {}) is None
    problem = node_worker.worker_start_problem(tmp_path, work)
    assert 'FACTORY_AGENT_OPENAI_BASE_URL' in problem and 'FACTORY_ACTOR_MODEL' in problem
    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.invalid/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-fixture')
    assert node_worker.worker_start_problem(tmp_path, work) is None


def test_worker_without_model_api_reports_unavailable_without_starting_a_turn(tmp_path, monkeypatch):
    from jiuwenswarm.factory import node_worker, run_pause

    monkeypatch.delenv('FACTORY_AGENT_OPENAI_BASE_URL', raising=False)
    with Controller(tmp_path).store as store:
        store.create_task(dict(task_id='run', objective='inspect the source'))
        result = asyncio.run(node_worker._run(dict(home=tmp_path, task_id='run', node_id='inspect',
                                                   turn=1, session_id='inspect-1')))
        assert result == 'ACTOR_UNAVAILABLE'
        assert 'FACTORY_AGENT_OPENAI_BASE_URL' in run_pause.current(store, 'run')['reason']
        assert run_pause.unworked_turns(store, 'run', 'inspect') == {1}
        assert not (tmp_path / 'sessions/run.jsonl').exists()


def test_native_worker_replays_node_context_and_binds_its_worktree(tmp_path, monkeypatch):
    import tomllib
    from jiuwenswarm.factory import agent_runtime, node_worker

    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.invalid/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-fixture')
    checkout = tmp_path / 'node-worktrees' / 'inspect'
    checkout.mkdir(parents=True)

    async def native_stream(request, config, *, role):
        assert role == 'actor' and request.params['model_name'] == 'actor-fixture'
        assert request.params['factory_turn'] == 2 and request.session_id == 'inspect-1'
        query = json.loads(request.params['query'])
        assert query['objective'] == 'inspect the source' and query['evidence_cursor'] == 7
        assert query['instructions'] and query['node_id'] == 'inspect'
        cc = tomllib.loads(config.read_text(encoding='utf-8'))['mcp_servers']['cc']
        assert cc['env']['FACTORY_NODE_ID'] == 'inspect'
        assert cc['env']['FACTORY_WORKSPACE'] == str(checkout)
        assert cc['args'][-2:] == ['--grant', 'process.exec']
        yield dict(event_type='chat.response', text='Waiting for the node check.')

    monkeypatch.setattr(agent_runtime, 'runtime_stream', native_stream)
    with Controller(tmp_path).store as store:
        store.create_task(dict(task_id='run', objective='inspect the source', allowed_effects=['process.exec']))
        error = asyncio.run(node_worker._run(dict(home=tmp_path, task_id='run', node_id='inspect', cwd=checkout,
            query=json.dumps(dict(node_id='inspect', evidence_cursor=7)), turn=2, session_id='inspect-1',
            grants=['process.exec', 'gpu.use'])))
        assert error is None
        assert 'Waiting for the node check.' in (tmp_path / 'sessions/run.jsonl').read_text(encoding='utf-8')


@pytest.mark.parametrize('existing_file', [False, True])
def test_native_worker_pauses_when_assigned_workspace_is_unavailable(tmp_path, monkeypatch, existing_file):
    from jiuwenswarm.factory import node_worker, run_pause

    monkeypatch.setenv('FACTORY_AGENT_OPENAI_BASE_URL', 'https://model.invalid/v1')
    monkeypatch.setenv('FACTORY_ACTOR_MODEL', 'actor-fixture')
    checkout = tmp_path / 'unavailable'
    if existing_file:
        checkout.touch()
    with Controller(tmp_path).store as store:
        store.create_task(dict(task_id='run', objective='inspect the source'))
        error = asyncio.run(node_worker._run(dict(home=tmp_path, task_id='run', node_id='inspect',
            cwd=checkout, turn=1, session_id='inspect-1')))
        assert error == 'ACTOR_UNAVAILABLE'
        assert 'Assigned node workspace' in run_pause.current(store, 'run')['reason']
        assert run_pause.unworked_turns(store, 'run', 'inspect') == {1}
        assert not (tmp_path / 'agent-workspace').exists()


def request(origin=None, host='factory.internal:19000', client='127.0.0.1', forwarded=None):
    headers = {'host': host, **({'origin': origin} if origin else {}),
               **({'x-forwarded-host': forwarded} if forwarded else {})}
    return SimpleNamespace(headers=headers, client=SimpleNamespace(host=client))


@pytest.mark.parametrize('case, ok', [
    (dict(origin='http://factory.internal:19000'), True),                       # same origin
    (dict(), True),                                                              # no Origin, from this machine
    (dict(client='::ffff:127.0.0.1'), True),                                     # ... over a dual-stack socket
    (dict(client='10.0.0.7'), False),                                            # no Origin, from the network
    (dict(origin='https://studio.example', forwarded='studio.example'), True),   # a reverse proxy on this machine
    (dict(origin='https://studio.example', forwarded='studio.example', client='10.0.0.7'), False),  # anyone else
    (dict(origin='https://evil.example'), False),
    (dict(origin='null'), False),
    (dict(origin='http://localhost:5175', host='127.0.0.1:19000'), True),       # the local dev proxy
    (dict(origin='http://localhost:8000', host='127.0.0.1:19000'), False),      # another local page
])
def test_cross_site_guard(case, ok, monkeypatch):
    monkeypatch.delenv('FACTORY_TRUSTED_PROXIES', raising=False)
    monkeypatch.delenv('FACTORY_TRUSTED_ORIGINS', raising=False)
    if ok:
        http.check_origin(request(**case))
    else:
        with pytest.raises(HTTPException):
            http.check_origin(request(**case))


def test_cross_site_guard_trusts_named_proxies_and_origins(monkeypatch):
    monkeypatch.setenv('FACTORY_TRUSTED_PROXIES', '10.0.0.7')
    http.check_origin(request(origin='https://studio.example', forwarded='studio.example', client='10.0.0.7'))
    http.check_origin(request(client='10.0.0.7'))
    monkeypatch.setenv('FACTORY_TRUSTED_ORIGINS', 'https://ops.example/')
    http.check_origin(request(origin='https://ops.example', client='10.0.0.9'))


def test_scheduler_detail_keeps_lab_delivery_and_each_workload_measurement(tmp_path):
    home = tmp_path / 'runs' / 'demo'
    ctrl = Controller(home)
    task = 'paired-placement'
    ctrl.store.create_task(dict(task_id=task, objective='Compare two placement profiles'))
    service = http.FactorySchedulerService(root=home.parent)
    run_id = scheduler_handoff.compute_run_id(home, task)
    request_id = 'labreq-fixture'
    ctrl.store.append_observation(task, dict(kind='lab_request', values=dict(
        request_id=request_id, package_id='labpkg-fixture')))
    ctrl.store.append_observation(task, dict(obs_id=f'{request_id}:state:running', kind='lab_status',
                                           values=dict(request_id=request_id, state='running')))
    with ctrl._lock():
        detail = service.detail(run_id)
        assert detail['controller_running']
        assert detail['final_outputs']['lab_delivery']['state'] == 'running'
        assert detail['final_outputs']['lab_report'] is None
    ctrl.store.append_observation(task, dict(kind='lab_report', values=dict(
        request_id=request_id, valid=True, verdict='pass', results=[
            dict(request='short', arm='control', metric='ttft', unit='s', value=1.5),
            dict(request='long', arm='control', metric='ttft', unit='s', value=8.5),
            dict(arm='control', metric='peak_memory', unit='bytes', value=2000),
        ])))
    detail = service.detail(run_id)
    outputs = detail['final_outputs']
    assert not detail['controller_running']
    assert outputs['lab_delivery']['state'] == 'reported'
    groups = outputs['lab_report']['request_metrics']
    assert [row['request'] for row in groups] == ['short', 'long', None]
    assert [row['per_arm_metrics']['control']['ttft']['value'] for row in groups[:2]] == [1.5, 8.5]
    assert outputs['lab_comparison'] is None
    comparison = dict(schema='factory.lab-comparison/1',
                      candidate=dict(lab_request=request_id), metrics=[dict(prompt_tokens=128, ttft_speedup=2)])
    ctrl.store.put_artifact(task, 'lab-comparison:' + request_id, json.dumps(comparison).encode(),
                            'application/vnd.factory.lab-comparison+json', None)
    assert service.detail(run_id)['final_outputs']['lab_comparison'] == comparison
    ctrl.store.close()
