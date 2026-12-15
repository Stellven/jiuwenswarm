"""Contract -> planner -> scheduler + node checks -> lab manager, offline.

Node contracts come from the contract, the plan from a planner (the stand-in, a task
file or FACTORY_PLANNER), the scheduler says what can run, every output is checked,
and only the deliver node hands the engine to the lab manager.
"""
import copy
import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from jiuwenswarm.factory import lab_build, node_contract, scheduler
from jiuwenswarm.factory.api import dispatch
from jiuwenswarm.factory.contract_v2 import problems as contract_problems
from jiuwenswarm.factory.lab_agent import CommandAdapter, LabAgent, serve
from jiuwenswarm.factory.lab_manager import LabManager
from jiuwenswarm.factory.node_check import NodeChecks
from jiuwenswarm.factory.planner import PlanError, contract_plan
from jiuwenswarm.factory.taskgraph import plan_get, plan_patch, seed_plan

from test_lab_build import RECIPES, git
from test_lab_manager import good_report, lab_task
from test_node_check import CC_YAML

from test_node_kit_fixtures import classify_capsule, contract_capsules, RoleReviewer, judge_candidate

pytestmark = pytest.mark.usefixtures('contract_capsules')

REPO = Path(__file__).resolve().parents[2]
STAR = REPO / 'jiuwenswarm/factory/contracts/star-deepseek-v2.json'
# The fake capsule verifier reads the working change when no patch file is given.
VERIFY = '''import json, subprocess, sys
packet = json.load(sys.stdin)
inputs = packet["inputs"]
diff = open(inputs["diff_path"]).read() if inputs.get("diff_path") else subprocess.run(
    ["git", "-C", inputs["checkout"], "diff", "HEAD"], capture_output=True, text=True).stdout
ok = "BAD" not in diff
checks = [dict(name="no_bad_marker", status="pass" if ok else "fail", stage="native CC execution", detail="")]
print(json.dumps(dict(outcome="ok", outputs=dict(done=ok, checks=checks))))
'''


def tiny_nodes():
    return dict(format='factory.node-contracts/2', nodes=[
        dict(node_id='integrate', kind='integrate', objective='Add the thing to the checkout, off by default.',
             requirement_ids=['C3', 'gate_unset_parity'], inputs=[{'name': 'source', 'from': 'task:source'}],
             outputs=[dict(name='change', kind='diff', criteria=['Off by default.'])],
             work=dict(helpful_ccs=['test.build_thing']),
             ccs=[dict(cc='test.build_thing', outputs=['change'], checker={'tools': [dict(tool='test.build_thing.verify', stage='native CC execution', outputs=['change'])]})], verifier=dict(review=True),
             hands_to='build'),
        dict(node_id='build', kind='build', objective='Bundle the change for the lab.', predecessors=['integrate'],
             inputs=[{'name': 'change', 'from': 'integrate.change'}],
             outputs=[dict(name='sources', kind='source_bundle')], node_limits=dict(build_attempts=1),
             ccs=[dict(cc='test.build_thing', outputs=['sources'], checker={'tools': []})], verifier=dict(review=False), hands_to='deliver'),
        dict(node_id='deliver', kind='deliver', objective='Send the build and the lab task to the lab manager.',
             requirement_ids=['A', 'C3', 'gate_unset_parity', 'client_ttft_ms'], predecessors=['build'],
             inputs=[{'name': 'sources', 'from': 'build.sources'}],
             outputs=[dict(name='lab_request', kind='lab_request')], ccs=[dict(cc='test.build_thing', outputs=['lab_request'], checker={'tools': []})], verifier=dict(review=False),
             hands_to='lab_manager')])


def write_contract(tmp_path, nodes):
    document = json.loads(STAR.read_text())
    document['extensions']['factory.node-contracts'] = nodes
    path = tmp_path / 'contract.json'
    path.write_text(json.dumps(document))
    return str(path)


def test_worker_loads_task_local_revision_by_digest(tmp_path, monkeypatch):
    import hashlib
    from jiuwenswarm.factory.contract import load_for_task

    folder = tmp_path / 'planner_handoff' / 'revisions'
    folder.mkdir(parents=True)
    revision = folder / 'checked-revision.json'
    revision.write_bytes(STAR.read_bytes())
    task = dict(task_id='fresh-worker', contract_id='star-deepseek-v2', constraints=dict(
        contract_revision=revision.stem, contract_sha256=hashlib.sha256(revision.read_bytes()).hexdigest()))
    monkeypatch.setenv('FACTORY_HOME', str(tmp_path))
    assert load_for_task(task, task['contract_id']).path == revision
    revision.write_bytes(revision.read_bytes() + b'\n')
    with pytest.raises(ValueError, match='pinned contract revision changed'):
        load_for_task(task, task['contract_id'])


def test_the_spark_contract_carries_valid_node_contracts():
    document = json.loads(STAR.read_text())
    assert contract_problems(document) == []
    nodes = node_contract.from_contract(document)['nodes']
    assert [n['node_id'] for n in nodes][0] == 'inspect_engine' and nodes[-1]['kind'] == 'deliver'
    assert node_contract.order(nodes)[-1] == 'deliver_to_lab' and len(nodes) == 9


@pytest.mark.parametrize('kind', ['diff', 'evidence', 'lab_request'])
def test_fresh_v1_node_contracts_require_conversion(kind, store, tmp_path):
    from jiuwenswarm.factory import node_finalize
    from jiuwenswarm.factory.contract import load, read_task_snapshot
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.story import load_source
    from scripts.factory.convert_node_contracts import convert

    current = tiny_nodes()
    node = dict(zip(('diff', 'evidence', 'lab_request'), current['nodes']))[kind]
    if kind == 'evidence':
        node['outputs'][0].update(kind=kind, criteria=['The fixture receipt is recorded.'])
        node['verifier']['review'] = True
    legacy = dict(format='factory.node-contracts/1', nodes=copy.deepcopy(current['nodes']))
    for item in legacy['nodes']:
        outputs = item.pop('ccs')[0]['checker']['tools']
        review = item.pop('verifier')['review']
        name = item['outputs'][0]['name']
        item['verifiers'] = [dict(output=name, review=review)]
        if outputs:
            item['verifiers'][0].update(verifier=outputs[0]['tool'], stage=outputs[0]['stage'])

    invalid = next(item for item in legacy['nodes'] if item['node_id'] == node['node_id'])
    guidance = node_contract.V1_CONVERSION_REQUIRED
    assert node_contract.problems(legacy, {'contract_id': 'unpublished-synthetic'}) == [guidance]
    assert node_contract.problems(dict(legacy, format=node_contract.FORMAT)) == [guidance]
    assert node_finalize.shape_problems(invalid) == [guidance]
    assert node_finalize.shape_problems(node) == []

    path = write_contract(tmp_path, legacy)
    task = dict(task_id='fresh', objective='Check the supplied contract', constraints={}, allowed_effects=[],
                target='spark-gb10', budget={'max_turns': 1, 'wall_clock_s': 1}, contract_id=path,
                initial_run_config={}, component_cc='test.build_thing',
                source={'subpath': 'fixture', 'pre_integration_commit': 'synthetic'})
    task_path = tmp_path / 'task.json'
    task_path.write_text(json.dumps(task))
    controller = Controller(store=store)
    with pytest.raises(ValueError, match=guidance):
        load(path)
    with pytest.raises(ValueError, match=guidance):
        controller.init_task(task_path)
    from jiuwenswarm.factory.store import NotFound
    with pytest.raises(NotFound):
        store.get_task('fresh')

    # Create a durable record as the persistence layer would have done before the format change.
    old_task = store.create_task(dict(task, task_id='historical'))
    assert node_contract.from_contract(read_task_snapshot(old_task, path)) == legacy
    assert node_contract.from_contract(load_source('historical', store.home)['_contract']) == legacy
    with pytest.raises(ValueError, match=guidance):
        seed_plan(store, old_task)
    assert plan_get(store, 'historical')['nodes'] == []

    updated = convert(legacy, {'build': ['test.build_thing'], 'deliver': ['test.build_thing']})
    assert updated == current
    v2_dir = tmp_path / 'current'
    v2_dir.mkdir()
    task_path.write_text(json.dumps(dict(task, contract_id=write_contract(v2_dir, updated))))
    assert controller.init_task(task_path) == 'fresh'
    assert len(plan_get(store, 'fresh')['nodes']) == 3


@pytest.mark.parametrize('change,message', [
    (lambda d: d['nodes'][0]['ccs'][0].update(outputs=['other']), 'no output other'),
    (lambda d: d['nodes'][1].update(predecessors=[]), 'must be a predecessor'),
    (lambda d: d['nodes'][0].update(predecessors=['deliver']), 'cycle'),
    (lambda d: d['nodes'][2].update(kind='build'), 'every leaf must be a deliver node'),
    (lambda d: d['nodes'][2]['requirement_ids'].append('Z9'), 'no arm, check or metric Z9'),
    (lambda d: d['nodes'][1]['verifier'].update(review='advisory'), 'boolean'),
    (lambda d: d['nodes'][1]['ccs'][0].update(checker={'tools': [{'tool': 'test.build_thing.verify', 'outputs': ['sources']}]}),
     'no candidate-bound input'),
    (lambda d: d['nodes'][1].update(hands_to='integrate'), 'must be a node that lists build'),
])
def test_node_contract_problems(change, message):
    document = tiny_nodes()
    change(document)
    contract = json.loads(STAR.read_text())
    found = node_contract.problems(document, contract)
    assert any(message in problem for problem in found), found


def finalize_planned_node(store, task_id, node_id):
    from jiuwenswarm.factory.node_finalize import draft_final

    task = store.get_task(task_id)
    node = next(n for n in plan_get(store, task_id)['nodes'] if n['node_id'] == node_id)
    declaration = node_contract.node(node_contract.for_task(task), node['node_contract'])
    final = draft_final(dict(declaration, stage='preliminary'))
    final['verifier']['review'] = True
    proposal = scheduler.finalize(store, task_id, node_id, final, 'Admit the fixture node')
    assert proposal['admitted'], proposal


def test_stand_in_planner_seeds_the_graph_and_the_scheduler_orders_it(store, monkeypatch):
    from jiuwenswarm.factory import scheduler_brief

    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: STAR.parents[1] / 'ccs')
    store.create_task(dict(task_id='s', objective='Speed up DeepSeek on the Spark', contract_id='star-deepseek-v2'))
    graph = seed_plan(store, store.get_task('s'))
    assert graph['history'][0]['planner'] == 'factory.planner.contract_plan'
    nodes = {n['node_id']: n for n in graph['nodes']}
    assert nodes['integrate_cache']['check']['ccs'][0]['checker']['tools'][0]['tool'] == 'engine.build_expert_weight_cache.verify'
    assert nodes['deliver_to_lab']['kind'] == 'deliver' and nodes['build_candidate']['resources'] == {'class': 'build'}
    assert [n['node_id'] for n in scheduler.next_work(store, 's')['to_finalize']] == ['inspect_engine']
    finalize_planned_node(store, 's', 'inspect_engine')
    work = scheduler.next_work(store, 's')
    assert [n['node_id'] for n in work['runnable']] == ['inspect_engine']
    assert work['waiting']['combine'].startswith('waiting for integrate_')
    first = work['runnable'][0]
    assert first['helpful_ccs'] == ['factory.engine_inspector', 'factory.source_workbench'] and first['hands_to'] == 'integrate_recorder'
    assert 'sign-off' in first['done_blocked_by']


def reverse_planner(task, contract, node_contracts):
    """A stand-in for another team's planner (FACTORY_PLANNER points here)."""
    plan = contract_plan(task, contract, node_contracts)
    plan['planner'] = 'test.reverse_planner'
    plan['nodes'][-1]['title'] = 'Hand over to the lab'
    return plan


def test_external_plans_are_checked_against_the_node_contracts(store, tmp_path, monkeypatch):
    path = write_contract(tmp_path, tiny_nodes())
    task = store.create_task(dict(task_id='p', objective='o', contract_id=path))
    good = dict(format='factory.plan/1', planner='someone', nodes=[
        dict(node_id='integrate'), dict(node_id='build', depends_on=['integrate']),
        dict(node_id='deliver', depends_on=['build', 'integrate'])])  # an extra ordering edge is fine
    missing = copy.deepcopy(good)
    missing['nodes'].pop(1)
    invented = copy.deepcopy(good)
    invented['nodes'].append(dict(node_id='tune_more', depends_on=['build']))
    unordered = copy.deepcopy(good)
    unordered['nodes'][1]['depends_on'] = []
    for plan, message in ((missing, 'build is not in the plan'), (invented, 'no node contract tune_more'),
                          (unordered, 'missing contract predecessors')):
        with pytest.raises(PlanError, match=message):
            seed_plan(store, task, plan)
    graph = seed_plan(store, task, good)
    assert graph['history'][0]['planner'] == 'someone'

    store.create_task(dict(task_id='q', objective='o', contract_id=path))
    monkeypatch.setenv('FACTORY_PLANNER', 'test_node_contracts:reverse_planner')
    graph = seed_plan(store, store.get_task('q'))
    assert graph['history'][0]['planner'] == 'test.reverse_planner'
    assert next(n for n in graph['nodes'] if n['node_id'] == 'deliver')['title'] == 'Hand over to the lab'


def test_a_task_file_can_carry_the_planners_plan(tmp_path):
    from jiuwenswarm.factory.controller import Controller
    path = write_contract(tmp_path, tiny_nodes())
    plan = dict(format='factory.plan/1', planner='planner-team', nodes=[
        dict(node_id='integrate'), dict(node_id='build', depends_on=['integrate']), dict(node_id='deliver', depends_on=['build'])])
    (tmp_path / 'plan.json').write_text(json.dumps(plan))
    task = dict(task_id='tf', objective='o', constraints={}, allowed_effects=['process.exec'], target='spark-gb10',
                budget={'max_turns': 3, 'wall_clock_s': 100}, contract_id=path, initial_run_config={},
                component_cc='engine.build_expert_weight_cache', source={'subpath': 'llama.cpp', 'pre_integration_commit': 'abc'},
                plan='plan.json')
    (tmp_path / 'task.json').write_text(json.dumps(task))
    controller = Controller(tmp_path / 'home')
    try:
        assert controller.init_task(tmp_path / 'task.json') == 'tf'
        graph = plan_get(controller.store, 'tf')
        assert graph['history'][0]['planner'] == 'planner-team' and len(graph['nodes']) == 3
        bad = dict(task, task_id='tf2', plan=dict(plan, nodes=plan['nodes'][:2]))
        (tmp_path / 'bad.json').write_text(json.dumps(bad))
        with pytest.raises(PlanError):
            controller.init_task(tmp_path / 'bad.json')
        with pytest.raises(Exception):
            controller.store.get_task('tf2')  # a refused plan creates no task
    finally:
        controller.store.close()


@pytest.fixture
def pipeline(store, tmp_path, monkeypatch):
    """A tiny contract planned by the stand-in, a fake capsule, a checkout and a lab mailbox."""
    ccs = tmp_path / 'ccs'
    (ccs / 'thing').mkdir(parents=True)
    (ccs / 'thing/cc.yaml').write_text(CC_YAML)
    (ccs / 'thing/run.py').write_text(VERIFY)
    (ccs / 'thing/METHOD.md').write_text('# Method\nKeep the feature off by default.\n')
    classify_capsule(ccs / 'thing')
    root = tmp_path / 'engine'
    root.mkdir()
    git(tmp_path, 'init', '-q', str(root))
    (root / 'CMakeLists.txt').write_text('cmake_minimum_required(VERSION 3.10)\nproject(hello C)\nadd_executable(hello main.c)\n')
    (root / 'main.c').write_text('#include <stdio.h>\nint main(void){printf("stock\\n");return 0;}\n')
    git(root, 'add', '-A')
    git(root, 'commit', '-q', '-m', 'base')
    base = git(root, 'rev-parse', 'HEAD')
    monkeypatch.setattr(lab_build, 'RECIPES', RECIPES)
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    monkeypatch.setenv('FACTORY_LAB_ROUTE', 'mailbox')
    store.create_task(dict(task_id='lt', objective='Make the thing faster', contract_id=write_contract(tmp_path, tiny_nodes()),
                           constraints={}))
    seed_plan(store, store.get_task('lt'))
    store.advance_decision('lt', 0, {'hypothesis': 'work the planned nodes'})
    return store, ccs, root, base


def mark_done(store, node_id, evidence):
    rev = plan_get(store, 'lt')['rev']
    return plan_patch(store, 'lt', {'update': [dict(node_id=node_id, state='done', evidence_ids=evidence)]}, rev, 1)


@pytest.mark.parametrize('route', [None, 'queue'], ids=['absent-env', 'explicit-queue'])
def test_actor_source_custody_uses_local_mailbox(store, tmp_path, monkeypatch, route):
    import asyncio
    from datetime import timedelta
    import tomllib

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from jiuwenswarm.factory import scheduler_brief
    from jiuwenswarm.factory.controller import configure_agent
    from jiuwenswarm.factory.final_binding import frozen_binding
    from jiuwenswarm.factory.lab_agent import QueueAdapter
    from jiuwenswarm.factory.lab_mailbox import Mailbox, request_id_for
    from jiuwenswarm.factory.lab_manager import custody_receipt, package_run_id
    from jiuwenswarm.factory.store import NotFound

    route_keys = ('FACTORY_LAB_ROUTE', 'FACTORY_LAB_MAILBOX', 'FACTORY_LAB_MANAGER_URL')
    for key in route_keys:
        monkeypatch.delenv(key, raising=False)
    if route is not None:
        monkeypatch.setenv('FACTORY_LAB_ROUTE', route)
    monkeypatch.setattr(scheduler_brief, 'ccs_root', lambda: STAR.parents[1] / 'ccs')
    root = tmp_path / 'checkout'
    git(tmp_path, 'init', '-q', str(root))
    (root / 'source.c').write_text('int value(void) { return 1; }\n')
    git(root, 'add', '-A')
    git(root, 'commit', '-qm', 'base')
    base = git(root, 'rev-parse', 'HEAD')
    (root / 'source.c').write_text('int value(void) { return 2; }\n')
    git(root, 'commit', '-qam', 'candidate')
    head_tree = git(root, 'rev-parse', 'HEAD^{tree}')

    task_id, node_id, cc = 'source-custody-route', 'publish_source', 'factory.lab_manager'
    declaration = tiny_nodes()['nodes'][-1]
    declaration['node_id'] = node_id
    declaration.pop('predecessors')
    declaration.pop('inputs')
    declaration['ccs'][0]['cc'] = cc
    path = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[declaration]))
    digest = hashlib.sha256(Path(path).read_bytes()).hexdigest()
    task = store.create_task(dict(task_id=task_id, objective='Publish exact source custody', contract_id=path,
                                  allowed_effects=['process.exec'], constraints=dict(lab_delivery='custody',
                                                                                    contract_sha256=digest)))
    seed_plan(store, task)
    finalize_planned_node(store, task_id, node_id)
    node, = plan_get(store, task_id)['nodes']
    binding = scheduler.bind_dispatch(store, task_id, node)
    assert binding == frozen_binding(store, task_id, node_id)

    config_path = configure_agent(task, ['process.exec'], store.home, node_id=node_id, cwd=root)
    config = tomllib.loads(config_path.read_text())['mcp_servers']['cc']
    assert {key: config['env'][key] for key in route_keys if key in config['env']} == (
        {} if route is None else {'FACTORY_LAB_ROUTE': route})
    params = StdioServerParameters(command=config['command'], args=config['args'],
                                   env=dict(config['env'], TMPDIR=str(tmp_path), PYTHONDONTWRITEBYTECODE='1'))

    async def actor_send():
        timeout = timedelta(seconds=config['startup_timeout_sec'])
        async with stdio_client(params) as (read, write), ClientSession(read, write, read_timeout_seconds=timeout) as session:
            await session.initialize()

            async def call(capability, **inputs):
                result = await session.call_tool('cc_call', dict(cc=cc, capability=capability, inputs=inputs))
                return result.structuredContent or json.loads(result.content[0].text)

            source = await call('source_bundle', checkout=str(root), base=base, recipe='source-only', include_base=True)
            assert source['state'] == 'succeeded', source
            subject = source['outputs']['result']['subject']
            compose = await call('compose', lab_task=lab_task(dict(stock=subject, cache=subject)), node_id=node_id)
            assert compose['state'] == 'succeeded', compose
            package_id = compose['outputs']['result']['package_id']
            inputs = dict(package_id=package_id, idem_key='candidate', wait_for_report=False)
            sent = await call('send', **inputs)
            replay = await call('send', **inputs) if route is None else None
            return subject, inputs, sent, replay

    subject, inputs, sent, replay = asyncio.run(actor_send())
    box = Mailbox(store.home / 'lab-mailbox')
    package = json.loads(store.artifact_bytes(task_id, 'lab-package:' + inputs['package_id']))
    request_id = request_id_for(task_id, inputs['package_id'], inputs['idem_key'], run_id=package_run_id(package))
    receipt_id = request_id + ':request'
    if route == 'queue':
        assert sent['state'] == 'failed', sent
        assert 'Source custody requires the mailbox route' in json.dumps(sent)
        assert not (box.root / 'requests' / request_id).exists()
        assert box.delivery_receipt(request_id) is None
        assert not store.query(task_id, kinds=['lab_request'])['items']
        with pytest.raises(NotFound):
            store.read_artifact(task_id, request_id + ':send-intent')
        return

    assert sent['state'] == replay['state'] == 'succeeded', (sent, replay)
    status = sent['outputs']['result']
    assert status == replay['outputs']['result']
    assert status['route'] == 'mailbox' and status['state'] == 'requested' and status['published']
    assert 'report_wait' not in status
    assert box.package(request_id) == package
    journal = box.delivery_receipt(request_id)
    assert journal['state'] == 'requested' and journal['package_id'] == inputs['package_id']
    assert journal['origin']['node_id'] == node_id
    assert box.delivery_queue() == [journal]
    published, = box.thread(request_id)['messages']
    assert published['type'] == 'request' and published['sender'] == 'factory'
    artifact = store.read_artifact(task_id, subject['identity']['artifact_id'])
    bundle = store.home / artifact['location']
    assert len(published['files']) == 2
    for attachment in published['files']:
        assert attachment['sha256'] == artifact['sha256']
        assert lab_build.sha256_file(box.file_path(request_id, attachment)) == artifact['sha256']
    source = lab_build.read_bundle(bundle)['source']
    assert source['base_bundle'] and source['base_commit'] == base and source['head_tree'] == head_tree
    receipt = store.read(task_id, receipt_id)
    assert receipt['values']['delivery'] == dict(node_id=node_id, dispatch=binding['digest'],
                                                 final_digest=binding['final_digest'], custody=True)
    assert custody_receipt(store, task, node) == receipt_id
    def refuse_queue(*_):
        pytest.fail('Source custody reached the in-process Lab queue')

    monkeypatch.setattr(QueueAdapter, 'unsupported', refuse_queue)
    manager = LabManager(store)
    assert manager.status(task_id, request_id) == status
    assert manager.report(task_id, request_id, expected_node_id=node_id)['state'] == 'requested'
    assert LabManager(store, route='queue').send(task_id, **inputs, actor_node=node_id) == status
    assert box.delivery_queue() == [journal]
    with pytest.raises(ValueError, match='another delivery dispatch or wait policy'):
        manager.send(task_id, **dict(inputs, wait_for_report=True), actor_node=node_id)
    assert not (store.home / 'lab-state' / 'factory-queue').exists()

    decision = store.advance_decision(task_id, 0, {'hypothesis': 'The sealed source is in Lab custody'})
    plan_patch(store, task_id, {'update': [dict(node_id=node_id, state='done', evidence_ids=[receipt_id])]},
               plan_get(store, task_id)['rev'], decision['rev'])
    done, = plan_get(store, task_id)['nodes']
    assert done['state'] == 'done'
    assert custody_receipt(store, task, done, done['evidence_ids']) == receipt_id


def test_source_custody_closes_before_worker_accepts_and_survives_lost_receipt(store, tmp_path, monkeypatch):
    import asyncio

    from jiuwenswarm.factory import run_record, telemetry
    from jiuwenswarm.factory.controller import Controller
    from jiuwenswarm.factory.lab_collect import collect_pending
    from jiuwenswarm.factory.lab_mailbox import request_id_for
    from jiuwenswarm.factory.lab_manager import package_run_id

    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    node_id = 'publish_source'
    monkeypatch.setenv('FACTORY_NODE_ID', node_id)
    monkeypatch.setattr(lab_build, 'RECIPES', RECIPES)
    root = tmp_path / 'engine'
    git(tmp_path, 'init', '-q', str(root))
    (root / 'code').write_text('base')
    git(root, 'add', '-A')
    git(root, 'commit', '-m', 'base')
    base = git(root, 'rev-parse', 'HEAD')
    (root / 'code').write_text('candidate')
    declaration = tiny_nodes()['nodes'][-1]
    declaration['node_id'] = node_id
    declaration.pop('predecessors')
    declaration.pop('inputs')
    path = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[declaration]))
    contract_bytes = Path(path).read_bytes()
    task_id = 'source-custody'
    store.create_task(dict(task_id=task_id, objective='Send exact source', contract_id=path,
                           constraints=dict(lab_delivery='custody', contract_sha256=hashlib.sha256(contract_bytes).hexdigest()),
                           budget=dict(max_turns=4, wall_clock_s=60)))
    store.put_artifact(task_id, 'fixture-contract', contract_bytes, 'application/json', None)
    seed_plan(store, store.get_task(task_id))
    finalize_planned_node(store, task_id, node_id)
    manager = LabManager(store, route='mailbox')
    shipped = manager.source_bundle(task_id, root, base, 'hello', include_base=True)
    package = manager.compose(task_id, lab_task(dict(stock=shipped['subject'], cache=shipped['subject'])),
                              contract_id=path, node_id=node_id)['package_id']
    sealed = json.loads(store.artifact_bytes(task_id, 'lab-package:' + package))
    assert run_record.run_metrics(store, task_id)['candidates_accepted'] == 0
    calls = []

    async def actor(_):
        request_id = request_id_for(task_id, package, 'candidate', run_id=package_run_id(sealed))
        original = manager._observation

        def lose_receipt(*_args):
            raise OSError('lost local commit')

        with monkeypatch.context() as fault:
            fault.setattr(manager, '_observation', lose_receipt)
            with pytest.raises(OSError, match='lost local commit'):
                manager.send(task_id, package, 'candidate')
        publication = manager.mailbox.delivery_receipt(request_id)
        assert publication['state'] == 'requested'
        assert run_record.run_metrics(store, task_id)['candidates_accepted'] == 0
        assert telemetry.summary(telemetry.read_events(store.home, task_id))['metrics']['candidates_accepted'] == 0
        assert manager._observation == original
        recovered = LabManager(store, route='auto')
        assert recovered.status(task_id, request_id)['route'] == 'mailbox'
        calls.append(recovered.send(task_id, package, 'candidate')['request_id'])
        assert recovered.mailbox.delivery_queue() == [publication]
        yield {'event': 'chat.final'}

    result = asyncio.run(Controller(store=store, facade=actor).run(task_id))
    request_id, = calls
    assert manager.mailbox.package(request_id)['schema'] == 'factory.lab-package/1'
    assert result['outcome'] == 'delivered' and plan_get(store, task_id)['nodes'][0]['state'] == 'done'
    events = telemetry.read_events(store.home, task_id)
    custody, = (event for event in events if event['event'] == 'lab.custody')
    assert custody['node_id'] == node_id and custody['record_id'] == request_id + ':request'
    assert telemetry.summary(events)['metrics']['candidates_accepted'] == 1
    assert run_record.run_metrics(store, task_id)['candidates_accepted'] == 1
    receipt = store.read(task_id, custody['record_id'])
    task = store.get_task(task_id)
    node, = plan_get(store, task_id)['nodes']
    assert telemetry.custody_publication(store, dict(task, constraints={}), {node_id: node}, receipt) is None
    assert telemetry.custody_publication(store, task, {node_id: dict(node, kind='build')}, receipt) is None
    assert telemetry.custody_publication(store, task, {node_id: node}, dict(receipt, obs_id='wrong:request')) is None
    assert [m['type'] for m in manager.mailbox.thread(request_id)['messages']] == ['request']
    agent = LabAgent(manager.mailbox, 'test-spark', 'command')
    agent.accept(request_id)
    agent.fail(request_id, 'Build failed')
    events = []
    collect_pending(store, manager, events.append)
    collect_pending(store, manager, events.append)
    assert len(events) == 1 and events[0]['state'] == 'failed'
    assert store.read(task_id, request_id + ':terminal')['values']['note'] == 'Build failed'
    assert plan_get(store, task_id)['nodes'][0]['state'] == 'done'


def test_contract_to_lab_manager_end_to_end(pipeline, tmp_path):
    store, ccs, root, base = pipeline
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])

    # integrate: the capsule verifier and the independent reviewer check the diff.
    (root / 'main.c').write_text('#include <stdio.h>\nint main(void){printf("cache\\n");return 0;}\n')
    with pytest.raises(ValueError, match='needs a current passing sign-off'):
        mark_done(store, 'integrate', ['lt'])
    ids, verdict = judge_candidate(checks, 'lt', 'integrate', {'change': {'checkout': str(root)}})
    assert 'Off by default.' in checks.reviewer.packets[-1]['contract']['outputs'][0]['criteria']
    change, = verdict['measurements']
    mark_done(store, 'integrate', ids)

    # build: the scheduler resolves its input to the passing check; the source bundle is checked by the host.
    finalize_planned_node(store, 'lt', 'build')
    work = scheduler.next_work(store, 'lt')
    build = work['runnable'][0]
    assert build['node_id'] == 'build' and build['inputs']['change']['value']['check'] == change['obs_id']
    assert build['limits_left'] == {'build_attempts': 1}
    shipped = LabManager(store, route='mailbox').source_bundle('lt', root, base, 'hello', include_base=True)
    build_task = store.get_task('lt')
    bad = checks.host_check(build_task, build, {'name':'sources','kind':'source_bundle'}, {'artifact_ids':['nope']})
    assert not bad['passed'] and 'no artifact nope' in bad['reason']
    ids, verdict = judge_candidate(checks, 'lt', 'build', {'sources': {'refs': {'artifact_ids': [shipped['artifact_id']]}}})
    sources, = verdict['measurements']
    assert sources['passed'] and sources['found']['bundles'][0]['head_tree'] == shipped['subject']['identity']['head_tree']
    mark_done(store, 'build', ids)

    # deliver: only the deliver node may compose; the lab request must cover the node's requirements.
    subjects = dict(stock=dict(kind='stock', identity=dict(name='stock llama.cpp')), cache=shipped['subject'])
    packet = {'inputs': {'lab_task': lab_task(subjects)}}
    with pytest.raises(ValueError, match='deliver node'):
        dispatch(store, 'lt', 'lab_manager.compose', packet)
    with pytest.raises(ValueError, match='not the contracted deliver node'):
        dispatch(store, 'lt', 'lab_manager.compose', {'inputs': dict(packet['inputs'], node_id='build')})
    # Subject names never stand in for checks or metrics: a lab task without the parity test fails the deliver check.
    finalize_planned_node(store, 'lt', 'deliver')
    thin = lab_task(subjects)
    thin['tests'] = [test for test in thin['tests'] if test['id'] != 'parity']
    thin['subjects']['gate_unset_parity'] = thin['subjects']['stock']
    thin_pkg = dispatch(store, 'lt', 'lab_manager.compose', {'inputs': dict(lab_task=thin, node_id='deliver')})
    thin_req = dispatch(store, 'lt', 'lab_manager.send', {'inputs': dict(package_id=thin_pkg['package_id'], idem_key='thin')})['request_id']
    deliver = next(n for n in plan_get(store, 'lt')['nodes'] if n['node_id'] == 'deliver')
    thin_check = checks.host_check(build_task, deliver, deliver['check']['outputs'][0], {'request_id':thin_req})
    assert not thin_check['passed'] and 'does not test gate_unset_parity' in thin_check['reason']
    composed = dispatch(store, 'lt', 'lab_manager.compose', {'inputs': dict(packet['inputs'], node_id='deliver')})
    request = dispatch(store, 'lt', 'lab_manager.send', {'inputs': dict(package_id=composed['package_id'], idem_key='go')})['request_id']
    ids, verdict = judge_candidate(checks, 'lt', 'deliver', {'lab_request': {'refs': {'request_id':request}}})
    request_check, = verdict['measurements']
    assert request_check['passed'] and request_check['found']['tests'] == ['parity', 'ttft'], request_check

    # The lab side: a command lab agent answers; the factory records the checked report.
    (tmp_path / 'report.json').write_text(json.dumps(good_report()))
    script = tmp_path / 'lab.py'
    script.write_text('import shutil, sys\nfrom pathlib import Path\nout = Path(sys.argv[2])\n'
                      '(out / "files" / "samples").write_text("[]")\n'
                      f'shutil.copy({str(tmp_path / "report.json")!r}, out / "report.json")\n')
    agent = LabAgent(LabManager(store, route='mailbox').mailbox, 'test-lab', 'command')
    LabManager(store, route='mailbox').cancel('lt', thin_req, 'Incomplete test package')
    agent.cancelled(thin_req)
    adapter = CommandAdapter(f'{sys.executable} {script} {{package}} {{output}}', tmp_path / 'work',
                             build_sources=True, build_cache=tmp_path / 'cache')
    serve(agent, adapter, once=True, log=lambda line: None)
    serve(agent, adapter, once=True, log=lambda line: None)
    recorded = LabManager(store, route='mailbox').report('lt', request)
    assert recorded['valid'], recorded['problems']
    graph = mark_done(store, 'deliver', ids + [recorded['evidence_id']])
    assert all(n['state'] == 'done' for n in graph['nodes']) and scheduler.next_work(store, 'lt')['delivered']


def test_node_limits_are_charged(pipeline):
    store, ccs, root, base = pipeline
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    (root / 'main.c').write_text('int main(void){return 0;}\n')
    mark_done(store, 'integrate', judge_candidate(checks, 'lt', 'integrate', {'change': {'checkout': str(root)}})[0])
    finalize_planned_node(store, 'lt', 'build')
    store.create_attempt('lt', dict(kind='build', idem_key='b1', fingerprint='f', request={'node_id': 'build'}))
    with pytest.raises(ValueError, match='used its build_attempts'):
        scheduler.charge(store, 'lt', 'build', 'build')
    scheduler.charge(store, 'lt', 'build', 'lab')  # other kinds have no limit here


def test_operator_excused_host_fault_frees_the_node_limit(pipeline):
    store, ccs, root, base = pipeline
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    (root / 'main.c').write_text('int main(void){return 0;}\n')
    mark_done(store, 'integrate', judge_candidate(checks, 'lt', 'integrate', {'change': {'checkout': str(root)}})[0])
    finalize_planned_node(store, 'lt', 'build')
    attempt = store.create_attempt('lt', dict(kind='build', idem_key='b1', fingerprint='f', request={'node_id': 'build'}))
    with pytest.raises(ValueError, match='still'):
        scheduler.excuse(store, 'lt', attempt['attempt_id'], 'bus missing')
    store.transition_attempt('lt', attempt['attempt_id'], 'running')
    store.transition_attempt('lt', attempt['attempt_id'], 'failed')
    with pytest.raises(ValueError, match='host fault'):
        scheduler.excuse(store, 'lt', attempt['attempt_id'], ' ')
    with pytest.raises(ValueError, match='used its build_attempts'):
        scheduler.charge(store, 'lt', 'build', 'build')
    assert scheduler.excuse(store, 'lt', attempt['attempt_id'], 'systemd user bus missing')['excused']
    assert scheduler.excuse(store, 'lt', attempt['attempt_id'], 'again')['already']
    scheduler.charge(store, 'lt', 'build', 'build')  # the limit is free again; the attempt record stays
    assert store.read('lt', attempt['attempt_id'])['state'] == 'failed'


# ---- review findings: the done rule and the hand-off cannot be bypassed --------------------------
def test_agents_cannot_drop_or_fake_contracted_work(pipeline):
    store, ccs, root, base = pipeline
    rev = plan_get(store, 'lt')['rev']
    attempts = [
        ({'cancel': [dict(node_id='build', reason='skip it')]}, 'stays covered'),
        ({'add': [dict(node_id='fake', kind='deliver', title='Fake delivery')]}, 'only the contracted deliver node'),
        ({'add': [dict(node_id='fake', kind='inspect', title='x', node_contract='does_not_exist')]}, 'no node contract'),
        ({'add': [dict(node_id='b2', kind='build', title='x', node_contract='build', depends_on=['integrate'])]},
         'keep the kind and checks'),
    ]
    for patch, message in attempts:
        with pytest.raises(ValueError, match=message):
            plan_patch(store, 'lt', patch, rev, 1)
    # A replacement that keeps the contract, its checks and its predecessors is fine.
    build = next(n for n in plan_get(store, 'lt')['nodes'] if n['node_id'] == 'build')
    replacement = dict(node_id='build_again', kind='build', title='Retry the bundle', node_contract='build',
                       check=build['check'], depends_on=['integrate'])
    graph = plan_patch(store, 'lt', {'add': [replacement],
                                     'supersede': [dict(node_id='build', by='build_again', reason='retry')]}, rev, 1)
    assert {n['node_id']: n['state'] for n in graph['nodes']}['build'] == 'superseded'


def test_check_inputs_scope_and_timing(pipeline, monkeypatch):
    store, ccs, root, base = pipeline
    (root / 'main.c').write_text('int main(void){return 0;} /* BAD */\n')
    (root.parent / 'innocent.diff').write_text('')
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    inputs = {'change': {'checkout': str(root), 'verifier_inputs': {'diff_path': str(root.parent / 'innocent.diff')}}}
    bad = checks.start('lt', 'integrate', 'cc:test.build_thing', candidates=inputs,
                       step_claim='applied patch', background=False)
    assert not bad['passed'] and 'set by the host' in bad['reason']

    (root / 'main.c').write_text('int main(void){return 1;}\n')
    inputs = {'change': {'checkout': str(root)}}
    ids, _ = judge_candidate(checks, 'lt', 'integrate', inputs)
    (root / 'main.c').write_text('int main(void){return 2;} /* BAD */\n')
    import jiuwenswarm.factory.node_check as node_check_module
    monkeypatch.setattr(node_check_module, '_spawn', lambda *a, **k: None)
    assert checks.start('lt', 'integrate', 'cc:test.build_thing', candidates=inputs, step_claim='new patch')['state'] == 'running'
    with pytest.raises(ValueError, match='sign-off'):
        mark_done(store, 'integrate', ids)


def test_the_checkout_must_still_hold_the_reviewed_work(pipeline):
    store, ccs, root, base = pipeline
    (root / 'main.c').write_text('int main(void){return 3;}\n')

    class Changing(RoleReviewer):
        def __call__(self, prompt, **session):
            (root / 'main.c').write_text('int main(void){return 4;} /* BAD */\n')
            return super().__call__(prompt, **session)
    checks = NodeChecks(store, reviewer=Changing(), ccs_roots=[ccs])
    result = checks.start('lt', 'integrate', 'cc:test.build_thing', candidates={'change': {'checkout': str(root)}},
                          step_claim='updated candidate', background=False)
    assert not result['passed'] and 'candidate changed during review' in result['reason']


def test_a_diff_allows_deterministic_host_check_without_review():
    from jiuwenswarm.factory.node_check import validate_spec
    document = tiny_nodes()
    document['nodes'][0]['verifier']['review'] = False
    assert node_contract.problems(document) == []
    assert validate_spec(node_contract.check_spec(document['nodes'][0])) is not None


def test_advisory_is_refused_in_format_two():
    document = tiny_nodes()
    document['nodes'][0]['verifier']['review'] = 'advisory'
    assert any('boolean' in p for p in node_contract.problems(document))


def test_authority_ceiling_and_idempotent_limits(pipeline):
    store, ccs, root, base = pipeline
    with pytest.raises(ValueError, match='beyond node n'):
        scheduler.check_ceiling(dict(node_id='n', authority_ceiling=dict(effects=[])), 'builder', 'submit')
    with pytest.raises(ValueError, match='allows workspace none'):
        scheduler.check_ceiling(dict(node_id='n', authority_ceiling=dict(workspace='none')), 'source_workbench', 'write')
    scheduler.check_ceiling(dict(node_id='n', authority_ceiling=dict(effects=['process.exec'])), 'builder', 'submit')
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    (root / 'main.c').write_text('int main(void){return 5;}\n')
    mark_done(store, 'integrate', judge_candidate(checks, 'lt', 'integrate', {'change': {'checkout': str(root)}})[0])
    finalize_planned_node(store, 'lt', 'build')
    store.create_attempt('lt', dict(kind='build', idem_key='b1', fingerprint='f', request={'node_id': 'build'}))
    scheduler.charge(store, 'lt', 'build', 'build', 'b1')  # a retry of the admitted job is not charged again
    with pytest.raises(ValueError, match='used its build_attempts'):
        scheduler.charge(store, 'lt', 'build', 'build', 'b2')


def test_renamed_plan_nodes_still_receive_their_inputs(pipeline):
    store, ccs, root, base = pipeline
    path = store.get_task('lt')['contract_id']
    store.create_task(dict(task_id='rn', objective='o', contract_id=path))
    seed_plan(store, store.get_task('rn'), dict(format='factory.plan/1', planner='renamer', nodes=[
        dict(node_id='p_integrate', node_contract='integrate'),
        dict(node_id='p_build', node_contract='build', depends_on=['p_integrate']),
        dict(node_id='p_deliver', node_contract='deliver', depends_on=['p_build'])]))
    store.advance_decision('rn', 0, {'hypothesis': 'renamed plan'})
    (root / 'main.c').write_text('int main(void){return 6;}\n')
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[ccs])
    ids, verdict = judge_candidate(checks, 'rn', 'p_integrate', {'change': {'checkout': str(root)}})
    passed, = verdict['measurements']
    plan_patch(store, 'rn', {'update': [dict(node_id='p_integrate', state='done', evidence_ids=ids)]}, 1, 1)
    finalize_planned_node(store, 'rn', 'p_build')
    build = scheduler.next_work(store, 'rn')['runnable'][0]
    assert build['node_id'] == 'p_build' and build['inputs']['change']['value']['check'] == passed['obs_id']


def test_blocked_verifier_reason_carries_the_diagnostics():
    from jiuwenswarm.factory.node_check import assess
    receipt = dict(state='blocked', reason='INVALID_INPUT',
                   diagnostics=[dict(code='INVALID_INPUT', message="Missing input ports: ['pack', 'source_pack']")])
    passed, _, reason = assess(receipt, 'native CC execution')
    assert not passed and reason == "verifier call blocked: INVALID_INPUT (Missing input ports: ['pack', 'source_pack'])"
    assert assess(dict(state='failed', reason='X'), 'fixture')[2] == 'verifier call failed: X'


@pytest.mark.parametrize('publish', [True, False])
def test_serial_delivery_counts_only_the_current_dispatch_publication_as_progress(
        store, contract_capsules, tmp_path, monkeypatch, publish):
    import asyncio
    from jiuwenswarm.factory.controller import Controller, STALL_TURNS
    from jiuwenswarm.factory.final_binding import freeze_binding
    from jiuwenswarm.factory.lab_manager import pending_reports
    from test_lab_manager import build

    task_id = 'report-progress'
    declaration = tiny_nodes()['nodes'][-1]
    declaration.pop('predecessors')
    declaration.pop('inputs')
    declaration['outputs'][0]['require_report'] = True
    path = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[declaration]))
    store.create_task(dict(task_id=task_id, objective='receive report', contract_id=path,
                           budget=dict(max_turns=STALL_TURNS + 2, wall_clock_s=120)))
    task = store.get_task(task_id)
    monkeypatch.setenv('FACTORY_NODE_ID', 'deliver')
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    manager = LabManager(store, route='mailbox')
    subjects = {name: dict(kind='native_build', identity=dict(executable_sha256=digest),
                          build_attempt_id=build(store, task_id, digest))
                for name, digest in [('cache', 'e' * 64), ('stock', 'a' * 64)]}
    package = manager.compose(task_id, lab_task(subjects), contract_id=path, node_id='deliver')['package_id']
    seed_plan(store, task)
    store.advance_decision(task_id, 0, {'hypothesis': 'receive the report'})
    finalize_planned_node(store, task_id, 'deliver')
    binding = freeze_binding(store, task_id, 'deliver', ccs_roots=[contract_capsules])
    turns, sent, waits = [], [], []

    async def actor(_):
        turns.append(len(turns) + 1)
        store.append_observation(task_id, dict(kind='lab_request', values=dict(
            request_id='stale-' + str(turns[-1]), delivery=dict(
                node_id='deliver', dispatch='previous-dispatch', final_digest=binding['final_digest']))))
        if publish and turns[-1] == STALL_TURNS:
            sent.append(manager.send(task_id, package, 'current')['request_id'])
        yield {'event': 'chat.final'}

    async def wait(seconds):
        assert turns[-1] == STALL_TURNS and len(sent) == 1
        assert pending_reports(store, task_id, plan_get(store, task_id)['nodes']) == {'deliver'}
        assert manager.mailbox.thread(sent[0])['state'] == 'requested'
        waits.append(seconds)
        controller.pause(task_id, 'test observed the controller waiting for the report')

    controller = Controller(store=store, facade=actor, sleep=wait)
    result = asyncio.run(controller.run(task_id))
    assert len(turns) == STALL_TURNS
    if publish:
        assert waits and result['outcome'] == 'paused' and controller._load(task_id)['idle_turns'] == 0
    else:
        assert not waits and result['outcome'] == 'partial' and 'without node progress' in result['stop_reason']


def test_report_required_delivery_closes_on_current_request(store, contract_capsules, tmp_path, monkeypatch):
    from jiuwenswarm.factory import final_binding
    from jiuwenswarm.factory.lab_manager import pending_reports
    from jiuwenswarm.factory.node_finalize import draft_final
    from test_lab_manager import build

    task_id = 'report-required'
    declaration = tiny_nodes()['nodes'][-1]
    declaration.pop('predecessors')
    declaration.pop('inputs')
    declaration['outputs'][0]['require_report'] = True
    path = write_contract(tmp_path, dict(format=node_contract.FORMAT, nodes=[declaration]))
    store.create_task(dict(task_id=task_id, objective='receive report', contract_id=path))
    task = store.get_task(task_id)
    monkeypatch.setenv('FACTORY_NODE_ID', 'deliver')
    monkeypatch.setenv('FACTORY_LAB_MAILBOX', str(tmp_path / 'mailbox'))
    manager = LabManager(store, route='mailbox')
    subjects = {name: dict(kind='native_build', identity=dict(executable_sha256=digest),
                          build_attempt_id=build(store, task_id, digest))
                for name, digest in [('cache', 'e' * 64), ('stock', 'a' * 64)]}
    package = manager.compose(task_id, lab_task(subjects), contract_id=path, node_id='deliver')['package_id']
    send_only = manager.send(task_id, package, 'before-final')['request_id']
    seed_plan(store, task)
    store.advance_decision(task_id, 0, {'hypothesis': 'receive the report'})
    weak = draft_final(dict(declaration, stage='preliminary'))
    weak['outputs'][0].pop('require_report')
    refused = scheduler.finalize(store, task_id, 'deliver', weak, 'omit report')
    assert not refused['admitted'] and 'passing lab report remains required' in str(refused['problems'])
    finalize_planned_node(store, task_id, 'deliver')
    binding = final_binding.freeze_binding(store, task_id, 'deliver', ccs_roots=[contract_capsules])
    node, = plan_get(store, task_id)['nodes']
    first = manager.send(task_id, package, 'first', wait_for_report=False)['request_id']
    current = manager.send(task_id, package, 'current')['request_id']
    origin = store.read(task_id, current + ':request')['values']['delivery']
    assert origin == dict(node_id='deliver', dispatch=binding['digest'], final_digest=binding['final_digest'])
    checks = NodeChecks(store, reviewer=RoleReviewer(), ccs_roots=[contract_capsules])
    def verify(request_id, report_id=None):
        refs = dict(request_id=request_id)
        if report_id:
            refs['report_id'] = report_id
        return checks.host_check(task, node, node['check']['outputs'][0], refs)
    assert pending_reports(store, task_id, [node]) == {'deliver'}
    assert not verify(send_only)['passed']
    assert not verify(current)['passed']
    assert not verify(current, first + ':report')['passed']
    agent = LabAgent(manager.mailbox, 'spark-lab', 'operator', 'spark-gb10')
    samples = tmp_path / 'samples.json'
    samples.write_text('[50,49,23,24]')
    agent.accept(current)
    agent.report(current, good_report(), {'samples': samples})
    report = manager.report(task_id, current)
    assert report['valid']
    assert pending_reports(store, task_id, [node]) == set()
    assert verify(current, report['evidence_id'])['passed']
    agent.accept(first)
    agent.report(first, good_report(), {'samples': samples})
    superseded = manager.report(task_id, first)
    assert superseded['valid']
    assert not verify(first, superseded['evidence_id'])['passed']
    ids, verdict = judge_candidate(checks, task_id, 'deliver',
                                  {'lab_request': {'refs': dict(request_id=current, report_id=report['evidence_id'])}})
    assert verdict['passed'], verdict
    def close(evidence):
        return plan_patch(store, task_id, {'update': [dict(node_id='deliver', state='done', evidence_ids=evidence)]},
                          plan_get(store, task_id)['rev'], 1)

    newest = manager.send(task_id, package, 'newest')['request_id']
    with pytest.raises(ValueError, match='current request'):
        close(ids)
    agent.accept(newest)
    agent.report(newest, good_report(), {'samples': samples})
    new_report = manager.report(task_id, newest)
    ids, verdict = judge_candidate(checks, task_id, 'deliver',
                                   {'lab_request': {'refs': dict(request_id=newest, report_id=new_report['evidence_id'])}})
    assert verdict['passed'], verdict
    close(ids)
    assert scheduler.next_work(store, task_id)['delivered']

    from jiuwenswarm.factory.taskgraph import operator_patch
    operator_patch(store, task_id, 'reopen', 'deliver', 'new dispatch')
    finalize_planned_node(store, task_id, 'deliver')
    new_binding = final_binding.freeze_binding(store, task_id, 'deliver', ccs_roots=[contract_capsules])
    assert new_binding['digest'] != binding['digest']
    node, = plan_get(store, task_id)['nodes']
    assert not verify(newest, new_report['evidence_id'])['passed']
    assert pending_reports(store, task_id, [node]) == set()


def test_custody_admission_rejects_added_semantic_review_and_extra_ccs():
    from jiuwenswarm.factory.node_contract import retained_checks

    prelim = {
        'stage': 'preliminary',
        'verifier': {'review': False},
        'ccs': [{'cc': 'mimo.moe_specialist', 'outputs': ['patch_a'], 'checker': {'tools': []}}],
        'slots': [],
    }
    # Flipping review False -> True on a custody/exploratory node is rejected
    flipped = {
        'stage': 'final',
        'verifier': {'review': True},
        'ccs': [{'cc': 'mimo.moe_specialist', 'outputs': ['patch_a'], 'checker': {'tools': []}}],
    }
    probs_flip = retained_checks(prelim, flipped, 'integrate_a', enforce_no_extra_review=True)
    assert any('must keep verifier.review false' in p for p in probs_flip)

    # Adding an extra unrequested CC on a custody/exploratory node is rejected
    extra_cc = {
        'stage': 'final',
        'verifier': {'review': False},
        'ccs': [
            {'cc': 'mimo.moe_specialist', 'outputs': ['patch_a'], 'checker': {'tools': []}},
            {'cc': 'factory.source_workbench', 'outputs': ['patch_a'], 'checker': {'tools': []}},
        ],
    }
    probs_extra = retained_checks(prelim, extra_cc, 'integrate_a', enforce_no_extra_review=True)
    assert any('cannot add extra CCs' in p for p in probs_extra)

    # Preserving review=False and original CCs passes cleanly
    clean = {
        'stage': 'final',
        'verifier': {'review': False},
        'ccs': [{'cc': 'mimo.moe_specialist', 'outputs': ['patch_a'], 'checker': {'tools': []}}],
    }
    assert retained_checks(prelim, clean, 'integrate_a', enforce_no_extra_review=True) == []

    # Mandatory review=True still cannot be turned off
    mandatory = dict(prelim, verifier={'review': True})
    weakened = dict(clean, verifier={'review': False})
    probs_weak = retained_checks(mandatory, weakened, 'integrate_a', enforce_no_extra_review=True)
    assert any('must stay on' in p for p in probs_weak)
