"""Node-check view and operator controls of the factory runs HTTP API.

Synthetic homes only: a small contract with four node contracts and its plan are written to tmp_path and
seeded without an agent, and node checks are written as host observations by the test. Nothing runs a model
or a controller.
"""
import json
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient
import pytest

from jiuwenswarm.factory import contract as contract_module, node_contract, taskgraph
from jiuwenswarm.factory.node_check import tool_entries
from jiuwenswarm.factory.store import Store
from jiuwenswarm.gateway.channel_manager.web import factory_http
from jiuwenswarm.gateway.channel_manager.web.factory_http import FactoryHttpService, attach_factory_routes

TID = 'synthetic-run'
CID = 'synthetic-checks'
CC = 'weights.build_muse_nvfp4_reader'
ACTOR = f'{CC}.inspect_scale_layout'
VERIFY = f'{CC}.verify'


def _node(node_id, kind, outputs, hands_to, predecessors=(), inputs=(), *, review=True, tools=(), work=None):
    value = dict(node_id=node_id, kind=kind, objective=f'Synthetic {node_id} step.', requirement_ids=['A'],
                 outputs=outputs, evidence_obligations=['captured_input_and_output'], node_limits={'turns': 5},
                 authority_ceiling={'effects': ['workspace.read', 'process.exec'], 'workspace': 'read'},
                 work=work or {'helpful_ccs': ['factory.engine_inspector']},
                 ccs=[dict(cc=CC, outputs=[output['name'] for output in outputs], checker=dict(tools=list(tools)))],
                 verifier=dict(review=review), hands_to=hands_to)
    if predecessors:
        value['predecessors'] = list(predecessors)
    if inputs:
        value['inputs'] = list(inputs)
    return value


def synthetic_contract(base):
    """A valid format-2 contract (top level from a base contract) with four small node contracts."""
    def evidence(name):
        return dict(name=name, kind='evidence', criteria=[f'{name} is recorded.'])
    nodes = [
        _node('pin_inputs', 'inspect', [evidence('pins')], 'convert'),
        _node('convert', 'integrate',
              [dict(name='converter', kind='diff', criteria=['Converts the fixture.']), evidence('pack')],
              'requantize', predecessors=['pin_inputs'], inputs=[{'name': 'pins', 'from': 'pin_inputs.pins'}],
              tools=[dict(outputs=['converter'], tool=VERIFY, stage='runtime acceptance',
                          inputs={'require_stage': 'runtime acceptance'}),
                     dict(outputs=['pack'], tool=f'{CC}.verify_pack', stage='native CC execution')],
              work={'helpful_ccs': [CC, 'factory.source_workbench'], 'capability': ACTOR}),
        _node('requantize', 'integrate', [evidence('small_pack')],
              'deliver_to_lab', predecessors=['convert']),
        _node('deliver_to_lab', 'deliver',
              [dict(name='lab_request', kind='lab_request', criteria=['Requests the lab run.'])],
              'lab_manager', predecessors=['requantize'], review=False),
    ]
    return dict(base, contract_id=CID,
                extensions={'factory.node-contracts': {'format': node_contract.FORMAT, 'nodes': nodes}})


PLAN = {'format': 'factory.plan/1', 'planner': 'synthetic test plan', 'nodes': [
    dict(node_id='pin_inputs', node_contract='pin_inputs', depends_on=[], title='Pin the inputs'),
    dict(node_id='convert', node_contract='convert', depends_on=['pin_inputs'], title='Convert the checkpoint'),
    dict(node_id='requantize', node_contract='requantize', depends_on=['convert'], title='Requantize the pack'),
    dict(node_id='deliver_to_lab', node_contract='deliver_to_lab', depends_on=['requantize'], title='Deliver to the lab'),
]}


def client(service):
    app = FastAPI()
    attach_factory_routes(app, service=service)
    return TestClient(app)


def check_values(node, output, entry, passed, **extra):
    return dict(format='factory.node-check/2', node_id=node, output=output, kind=entry['kind'], entry=entry,
                key=f'{node}-{output}-{passed}', state='finished', passed=passed,
                reason='passed' if passed else 'verifier failed: split_order', seconds={'total': 3.0}, **extra)


@pytest.fixture
def home(tmp_path):
    root = tmp_path / 'runs'
    # The task names its contract file by path (inside the run root), so the controller CLI finds it too.
    contract = root / 'contracts' / f'{CID}.json'
    contract.parent.mkdir(parents=True)
    base = json.loads((contract_module.CONTRACTS / 'star-deepseek-v2.json').read_text(encoding='utf-8'))
    contract.write_text(json.dumps(synthetic_contract(base)), encoding='utf-8')
    home = root / 'home'
    with Store(home) as store:
        store.create_task(dict(task_id=TID, objective='Synthetic node-check view', budget={}, source={},
                               contract_id=str(contract), allowed_effects=['process.exec', 'workspace.read']))
        taskgraph.seed_plan(store, store.get_task(TID), PLAN)
        node = next(n for n in taskgraph.plan_get(store, TID)['nodes'] if n['node_id'] == 'convert')
        entries = {e['name']: e for e in tool_entries(node['check'])}
        verifier = dict(cc=CC, capability='verify', passed=False, stage_reached=None,
                        reason='split_order failed', checks=[dict(name='source_map', status='pass', stage='fixture', detail='ok'),
                                                             dict(name='split_order', status='fail', stage='fixture', detail='up first')])
        store.append_observation(TID, dict(obs_id='node-check:convert:converter:1:a', kind='node_check',
                                           values=check_values('convert', 'converter', entries['converter'], False, verifier=verifier)))
        review = dict(verdict='pass', summary='fine', findings=[dict(severity='minor', file='a.py', line=1, problem='name')],
                      passed=True, reason='passed', reviewer='codex', packet_artifact='p', reply_artifact='r')
        store.append_observation(TID, dict(obs_id='node-check:convert:pack:2:b', kind='node_check',
                                           values=check_values('convert', 'pack', entries['pack'], True, review=review)))
    return root, home


def test_detail_serves_node_contract_work_and_compact_checks(home):
    root, _ = home
    service = FactoryHttpService(roots=[root])
    rid = service.listing()['runs'][0]['id']
    detail = service.detail(rid)
    view = detail['node_checks']['convert']
    assert CC in view['helpful_ccs']
    assert view['capability'] == ACTOR
    outputs = {o['name']: o for o in view['outputs']}
    assert outputs['converter']['stage'] == 'runtime acceptance' and outputs['converter']['review'] is True
    converter = outputs['converter']['checks'][-1]
    assert converter['passed'] is False and converter['same_settings'] is True and converter['superseded'] is False
    assert [c['name'] for c in converter['verifier']['checks']] == ['source_map', 'split_order']
    pack = outputs['pack']['checks'][-1]
    assert pack['review']['verdict'] == 'pass' and pack['review']['findings'][0]['severity'] == 'minor'
    assert 'entry' not in pack  # compact: the full settings stay in the record
    assert set(detail['node_checks']) >= {'pin_inputs', 'deliver_to_lab'}
    assert detail['controls'] == dict(operator=True, running=False, outcome=None, stop_reason=None,
                                      pause=True, resume=False, resume_mode=None, revise=True, revise_apply=True)


def test_operator_routes_guard_origin_body_and_live_homes(home, monkeypatch):
    root, path = home
    service = FactoryHttpService(roots=[root])
    rid = service.listing()['runs'][0]['id']
    api = client(service)
    calls = []

    class Fake:
        def __init__(self, at):
            self.at = at

        def operator(self, task_id, op, node_id, reason):
            calls.append((self.at, task_id, op, node_id, reason))
            with Store(self.at) as store:
                return taskgraph.operator_patch(store, task_id, op, node_id, reason)

    monkeypatch.setattr(factory_http, 'operator_controller', Fake)
    url = f'/api/factory/runs/{rid}/nodes/requantize/hold'
    assert api.post(url, json={'reason': 'x'}, headers={'origin': 'http://evil.invalid'}).status_code == 403
    assert api.post(url, json={'reason': ' '}).status_code == 400
    assert api.post(url, json={'reason': 'x', 'extra': 1}).status_code == 400
    assert api.post(f'/api/factory/runs/{rid}/nodes/requantize/delete', json={'reason': 'x'}).status_code == 404
    assert api.post(f'/api/factory/runs/{rid}/nodes/..%2Fx/hold', json={'reason': 'x'}).status_code in (400, 404)
    assert calls == []
    response = api.post(url, json={'reason': 'check the recipe first'}, headers={'origin': 'http://testserver'})
    assert response.status_code == 200, response.text
    assert response.json()['held'] == ['requantize']
    assert calls == [(path.resolve(), TID, 'hold', 'requantize', 'check the recipe first')]
    detail = service.detail(rid)
    assert next(n for n in detail['graph']['nodes'] if n['node_id'] == 'requantize')['hold'] == 'check the recipe first'
    # The controller refuses what the graph refuses; the HTTP layer reports it.
    assert api.post(f'/api/factory/runs/{rid}/nodes/requantize/release', json={'reason': 'ok'}).status_code == 200
    refused = api.post(f'/api/factory/runs/{rid}/nodes/requantize/release', json={'reason': 'again'})
    assert refused.status_code == 422 and 'not held' in refused.json()['detail']


def test_operator_controls_refuse_exported_bundles(tmp_path, monkeypatch):
    bundle = tmp_path / 'bundle'
    (bundle / 'records').mkdir(parents=True)
    (bundle / 'records/tasks.json').write_text(json.dumps([dict(task_id='exported', objective='Bundle', budget={}, source={})]))
    (bundle / 'MANIFEST.json').write_text('{}')
    monkeypatch.setattr(factory_http, 'operator_controller', lambda at: pytest.fail('bundle reached the controller'))
    service = FactoryHttpService(roots=[bundle])
    rid = service.listing()['runs'][0]['id']
    api = client(service)
    assert service.detail(rid)['controls'] is None
    assert api.post(f'/api/factory/runs/{rid}/nodes/a/hold', json={'reason': 'x'}).status_code == 403
    assert api.post(f'/api/factory/runs/{rid}/resume', json=dict(confirm=True, reason='resume')).status_code == 403


def test_run_controls_execute_confirmed_native_commands_without_running_controller(home, monkeypatch):
    root, path = home
    service = FactoryHttpService(roots=[root])
    rid = service.listing()['runs'][0]['id']
    api = client(service)
    url = f'/api/factory/runs/{rid}'
    confirmed = dict(confirm=True, reason='inspect evidence')
    assert api.post(url + '/resume', json=confirmed).status_code == 409
    assert api.post(url + '/pause', json=dict(confirmed, confirm=False)).status_code == 400
    assert api.post(url + '/pause', json=confirmed, headers={'origin': 'http://evil.invalid'}).status_code == 403
    paused = api.post(url + '/pause', json=confirmed)
    assert paused.status_code == 200, paused.text
    state = api.get(url + '/state').json()
    assert state['controls']['resume'] is True
    assert state['run_state']['state'] == 'paused'
    assert state['run_state']['reason'] == confirmed['reason']
    assert (path / 'PAUSE.md').is_file()
    assert api.get(url + '/nodes/convert').status_code == 200
    assert api.get(url + '/nodes/fake').status_code == 404
    assert api.get(url + '/nodes/convert/diff?output=converter').status_code == 404
    graph_before = service.detail(rid)['graph']['rev']
    before = {p.name: p.read_bytes() for p in path.glob('factory.sqlite*')}
    preview = api.post(url + '/revise', json=dict(confirmed, dry_run=True))
    assert preview.status_code == 200, preview.text
    assert preview.json()['dry_run'] is True and preview.json()['applied'] is False
    assert service.detail(rid)['graph']['rev'] == graph_before
    assert {p.name: p.read_bytes() for p in path.glob('factory.sqlite*')} == before
    monkeypatch.setattr(service, '_running', lambda at: True)
    assert api.post(url + '/revise', json=dict(confirmed, dry_run=False)).status_code == 409
    monkeypatch.setattr(service, '_running', lambda at: False)
    applied = api.post(url + '/revise', json=dict(confirmed, dry_run=False))
    assert applied.status_code == 200, applied.text
    assert applied.json()['dry_run'] is False
    resumed = api.post(url + '/resume', json=dict(confirmed, reason='-checked'))
    assert resumed.status_code == 200, resumed.text
    assert resumed.json()['reason'] == '-checked'
    assert not (path / 'PAUSE.md').exists()
    assert not (path / 'launch.log').exists()
    assert api.get(url + '/state').json()['controls']['resume'] is False
    assert api.post(url + '/resume', json=confirmed).status_code == 409


def test_historical_native_home_is_read_only(home):
    root, path = home
    service = FactoryHttpService(roots=[root], historical_roots=[path])
    api = client(service)
    run = service.listing()['runs'][0]
    assert run['read_only'] and run['status'] == 'replay'
    url = f"/api/factory/runs/{run['id']}"
    assert api.get(url + '/state').json()['controls'] is None
    for action in ('pause', 'resume', 'revise', 'nodes/convert/hold'):
        payload = dict(reason='test') if action.startswith('nodes/') else dict(confirm=True, reason='test')
        if action == 'revise':
            payload['dry_run'] = True
        assert api.post(url + '/' + action, json=payload).status_code == 403


def test_legacy_partial_run_can_resume_but_externally_owned_run_requires_confirmed_pause_clear(home, tmp_path, monkeypatch):
    root, path = home
    owned = tmp_path / 'owned-home'
    owned_id = 'stepped-run'
    with Store(owned) as store:
        store.create_task(dict(task_id=owned_id, objective='Run started by its own step launcher', budget={}, source={},
                               constraints={'execution_owner': 'step launcher'}, allowed_effects=[]))
    for candidate, task_id in ((path, TID), (owned, owned_id)):
        session = candidate / 'sessions'
        session.mkdir(exist_ok=True)
        (session / f'{task_id}.state.json').write_text(json.dumps(dict(outcome='partial')))
    service = FactoryHttpService(roots=[root, owned], featured_runs=f'owned-home/{owned_id}')
    ids = {run['task_id']: run for run in service.listing()['runs']}
    assert ids[owned_id]['featured'] and not ids[TID].get('featured')
    api = client(service)
    started = []
    monkeypatch.setattr(factory_http.subprocess, 'Popen',
                        lambda command, **kw: started.append(command) or SimpleNamespace(pid=4321))
    legacy = f"/api/factory/runs/{ids[TID]['id']}"
    stepped = f"/api/factory/runs/{ids[owned_id]['id']}"
    assert api.get(legacy + '/state').json()['controls']['resume_mode'] == 'start_controller'
    response = api.post(legacy + '/resume')
    assert response.status_code == 202 and response.json()['pid'] == 4321
    assert started[0][-7:] == ['resume', TID, '--plain', '--grant', 'process.exec', '--grant', 'workspace.read']
    assert api.get(stepped + '/state').json()['controls']['resume_mode'] is None
    assert api.post(stepped + '/resume').status_code == 400
    assert api.post(stepped + '/resume', json=dict(confirm=True, reason='checked')).status_code == 409
    assert len(started) == 1


def test_unconfigured_service_lists_nothing_and_reports_no_measurements(monkeypatch):
    for name in ('FACTORY_RUN_ROOTS', 'FACTORY_HISTORY_ROOTS', 'FACTORY_MEASUREMENT_ROOT', 'FACTORY_LIVE_DEMOS',
                 'FACTORY_FEATURED_RUNS', 'FACTORY_ENGINE_BENCH_ROOT', 'FACTORY_ENGINE_BENCH_TASKS'):
        monkeypatch.delenv(name, raising=False)
    service = FactoryHttpService()
    assert service.roots == () and service.historical_roots == () and service.engine_bench_root is None
    api = client(service)
    assert api.get('/api/factory/runs').json()['runs'] == []
    assert api.get('/api/factory/engine-bench').json() == {'schema': 'engine-bench/1', 'status': 'unavailable', 'rows': []}
    assert api.get('/api/factory/measurements').status_code == 200
