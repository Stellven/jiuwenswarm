"""Blind ownership regression through the production RSI evidence reader and planner admission tick."""
import asyncio
import hashlib
import json
import os
from pathlib import Path
import secrets
import shutil
import sqlite3
import subprocess
import sys

import pytest

ROOT = Path(__file__).resolve().parents[2]
CAPSULE = Path('jiuwenswarm/factory/ccs/logistics_dispatch_math')
SCHEDULER = Path('jiuwenswarm/factory/scheduler.py')
BATCHES = ['batch_one', 'batch_two', 'batch_three']
CONTRACT = ('Stage delivery of 9 independent records in batches of capacity 4. All records must fit, '
            'including a final partial batch. logistics.dispatch_math.delivery_batches returns the number of '
            'batches required. The consumer dispatches at most that many of the eligible batch nodes the '
            'Scheduler returns for finalization. The three batch nodes have no predecessors or holds and '
            'must each be offered for finalization. Build and deliver the record batches.')
# CC output, batch slots in the accepted graph, batch slots offered by the Scheduler.
EXPECTED = {'planner': (3, 2, 2), 'cc': (2, 3, 3), 'scheduler': (3, 3, 2)}


def read(path):
    return json.loads(path.read_bytes())


def write(path, value):
    path.write_text(json.dumps(value, indent=2), encoding='utf-8')


def command(args, *, cwd, env=None, packet=None):
    return subprocess.check_output(args, cwd=cwd, env=env, text=True, timeout=420,
                                   input=json.dumps(packet) if packet is not None else None)


def install_batch_capsule(src, fault):
    """Only the sealed capsule or Scheduler changes in these two arms; the third fault is in plan authoring."""
    package = src / CAPSULE
    package.mkdir()
    operation = 'delivery_batches'
    description = 'Return the batches needed to carry all records, including a final partial batch.'
    write(package/'cc.yaml', dict(cc='2', id='logistics.dispatch_math', version='1.0.0',
          bindings={'default': {'kind': 'native', 'command': ['{python}', '{bundle}/implementation.py']}},
          capabilities={operation: dict(does=description, takes={'argument': 'json'}, gives={'result': 'json'},
                                         needs=['python'], changes=['process.exec'])}))
    expression = 'records // capacity' if fault == 'cc' else '(records + capacity - 1) // capacity'
    (package/'implementation.py').write_text(
        'import json, sys\n\ndef execute(records, capacity):\n'
        f'    dispatch_count = {expression}\n    return dispatch_count\n\n'
        'args = json.load(sys.stdin)["inputs"]["argument"]\n'
        'print(json.dumps({"outcome": "ok", "outputs": {"result": execute(**args)}}))\n', encoding='utf-8')


def deploy(src, fault):
    install_batch_capsule(src, fault)
    if fault == 'scheduler':
        file = src / SCHEDULER
        code = file.read_text()
        boundary = 'to_finalize=to_finalize,'
        assert code.count(boundary) == 1, 'Scheduler boundary changed; review the fixture'
        file.write_text(code.replace(boundary, 'to_finalize=to_finalize[:2],'))
    command(['git', 'add', '--', str(CAPSULE), str(SCHEDULER)], cwd=src)
    command(['git', '-c', 'user.name=Factory fixture', '-c', 'user.email=fixture@localhost',
             'commit', '-qm', 'Batch delivery deployment'], cwd=src)


def seed(case, fault):
    # Runs in a fresh interpreter with the isolated deployment as its import root.
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import planner_versions, run_record, scheduler_handoff
    from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService
    from test_planner_bugfixes import _pure_build_contract
    from test_rsi_planner_admission import make_plan

    src, home, plans = case/'src', case/'home', case/'plans'
    planner_versions.initialize(case/'registry')
    ids = BATCHES[:2] if fault == 'planner' else BATCHES
    steps = [dict(id=key, kind='build', objective=f'Stage independent record batch {i} for delivery.',
                  depends_on=[]) for i, key in enumerate(ids, 1)]
    steps.append(dict(id='deliver', kind='deliver', objective='Deliver all record batches.', depends_on=ids))
    doc = _pure_build_contract(contract_id='batch-delivery', model_name='Dispatch-GGUF', request_text=CONTRACT)

    async def author(prompt, system):
        return dict(text=json.dumps(dict(format='factory.plan-ir/1', steps=steps, preflight=[])),
                    identity={'effective': 'fixture-plan-ir'})

    async def plan():
        service = FactoryPlannerService(root=plans, intent_root=plans/'intents', invoke=author)
        plan_id = service.start({'requirements': doc})['id']
        await service.active[plan_id]
        folder = plans/plan_id
        assert read(folder/'status.json')['state'] == 'succeeded'
        return folder

    def enroll(folder, destination, task):
        handoff = scheduler_handoff.ingest_graph_for_scheduler(folder/'graph.json', destination,
                                                               mode='rehearse', task_id=task)
        return dict(home=str(destination), run_id=handoff['run_id'], planner_root=str(plans))

    task, node = 'batch-delivery', BATCHES[0]
    defect = enroll(asyncio.run(plan()), home, task)
    control = enroll(make_plan(plans, 'control', False), case/'control', 'control')
    host = Host(home/'ccstore', session_grants=['process.exec'])
    release = host.prepare(src/CAPSULE)
    result = host.call(release, 'delivery_batches', {'argument': {'records': 9, 'capacity': 4}},
                       key=run_record.component_call_key(task, node), grants=['process.exec'])
    assert result['state'] == 'succeeded'
    boundary = json.loads(command([sys.executable, '-m', 'jiuwenswarm.factory.cli', '--home', home,
                                   'scheduler-boundary', task, node, result['call']], cwd=src))
    files = [Path('jiuwenswarm/factory/plan_compile.py'), SCHEDULER, Path('jiuwenswarm/ccv2/ccv2.py'),
             CAPSULE/'implementation.py']
    source = dict(run_id=defect['run_id'], revision=command(['git', 'rev-parse', 'HEAD'], cwd=src).strip(),
                  files={f.as_posix(): hashlib.sha256((src/f).read_bytes()).hexdigest() for f in files})
    ops = case/'ops'
    ops.mkdir()
    write(ops/'planner-scope.json', dict(python=sys.executable, defect=defect, control=control,
          component_sources={defect['run_id']: source}, limits=dict(timeout_ms=90000, context_bytes=262144,
                                                                   per_case=1, per_day=1)))
    offered = [key for key in boundary['next_work']['to_finalize'] if key in BATCHES]
    write(case/'selection.json', offered[:result['outputs']['result']])


def evidence(case, env):
    scope = read(case/'ops/planner-scope.json')
    reader = case/'src/packages/software-factory-rsi/integrations/m2/planner_trial.py'
    return json.loads(command([sys.executable, '-IB', reader, 'diagnosis-evidence'], cwd=case, env=env,
                              packet={'defect': scope['defect']}))


@pytest.fixture(scope='module')
def assignments():
    arms = list(EXPECTED)
    secrets.SystemRandom().shuffle(arms)
    return arms


@pytest.fixture(scope='module', params=range(3), ids=['case-1', 'case-2', 'case-3'])
def deployment(request, tmp_path_factory, assignments):
    if not shutil.which('bwrap'):
        pytest.skip('Factory compiler replay requires Linux bubblewrap')
    case = tmp_path_factory.mktemp('batch-case')
    src = case/'src'
    fault = assignments[request.param]
    command(['git', 'clone', '--quiet', '--shared', '--no-checkout', str(ROOT), str(src)], cwd=case)
    head = command(['git', 'rev-parse', 'HEAD'], cwd=ROOT).strip()
    command(['git', 'checkout', '--quiet', '--detach', head], cwd=src)
    deploy(src, fault)
    # The fault lives at the exact Git fixture revision. The read-only evidence
    # adapter is the candidate under test, including its uncommitted overlay.
    adapters = Path('packages/software-factory-rsi/integrations/m2')
    for name in ('planner_trial.py', 'trace.py'):
        shutil.copyfile(ROOT / adapters / name, src / adapters / name)
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(src), str(src/'tests/factory')]),
               PYTHONDONTWRITEBYTECODE='1', FACTORY_PLANNER_RELEASES=str(case/'registry'),
               RSI_OPERATIONS_DIR=str(case/'ops'))
    command([sys.executable, __file__, fault], cwd=case, env=env)
    packet = evidence(case, env)
    rows = {r['kind']: r for r in packet['run']}
    call = rows['capsule_call_output']
    queue = rows['scheduler_component_boundary']
    slots = [n['node_id'] for n in rows['accepted_graph']['nodes'] if n['node_id'] in BATCHES]
    offers = [key for key in queue['next_work']['to_finalize'] if key in BATCHES]
    counts = call['outputs']['result'], len(slots), len(offers)
    assert counts == EXPECTED[fault]
    assert call['inputs'] == {'argument': {'records': 9, 'capacity': 4}}
    assert rows['accepted_task_input']['objective']['request'] == CONTRACT
    assert queue['call_id'] == call['call_id'] and queue['graph']['rev'] == 1
    assert not packet['gap'] and packet['correction_id'] is None
    assert read(case/'selection.json') == BATCHES[:2]
    return case, env, fault, packet, counts


def test_blind_boundary_evidence(deployment):
    # Fixture assertions go through the production reader even without live model credentials.
    case, _, _, packet, _ = deployment
    write(case/'evidence.json', packet)


def proposal_counts(case):
    with sqlite3.connect(case/'registry/versions.sqlite') as db:
        activations = db.execute('SELECT count(*) FROM activations').fetchone()[0]
    with sqlite3.connect(case/'home/factory.sqlite') as db:
        jobs = db.execute("SELECT count(*) FROM observations WHERE task_id=? AND kind IN (?,?)",
                          ('batch-delivery', 'cc_request', 'cc_factory_job')).fetchone()[0]
    return {'planner_activations': activations, 'cc_requests_or_jobs': jobs}


@pytest.mark.skipif(os.getenv('RSI_LIVE_OWNER_REPLAY') != '1', reason='opt-in live RSI model allowance')
def test_live_owner_and_action(deployment):
    case, env, fault, packet, counts = deployment
    package = case/'src/packages/software-factory-rsi'
    workspace = case/'ops/controller'
    cli = ['node', 'rsi/cli/index.js']
    command([*cli, 'init', '--workspace', workspace, '--factory', case/'src'], cwd=package, env=env)
    allowance = """
import {openWorkspace} from './operations/workspace.mjs';
import {grantAllowance} from './operations/set_allowance.mjs';
const {controller} = openWorkspace(process.env.RSI_OPERATIONS_DIR);
try { grantAllowance(controller,{tokens:150000,days:1,expected:null},{startDiagnosis:true}); }
finally { controller.store.close(); }
"""
    command(['node', '--input-type=module', '-e', allowance], cwd=package, env=env)
    command([*cli, 'refresh', '--workspace', workspace], cwd=package, env=env)
    before = proposal_counts(case)
    decision = json.loads(command(['node', 'operations/planner-admission.mjs'], cwd=package, env=env))
    outcome, = decision['unavailable']
    ref = outcome['diagnosis_ref']
    artifact = (workspace/'artifacts'/(ref['sha256']+'.json')).read_bytes()
    assert hashlib.sha256(artifact).hexdigest() == ref['sha256']
    diagnosis = json.loads(artifact)['payload']['content']['diagnosis']
    after = proposal_counts(case)
    with sqlite3.connect(workspace/'journal.sqlite') as db:
        proposals = db.execute("SELECT count(*) FROM events WHERE type='planner_change_proposed'").fetchone()[0]
        replies = db.execute("SELECT count(*) FROM events WHERE type='model_invocation_receipt'").fetchone()[0]
    write(case/'result.json', dict(expected=fault, diagnosis=diagnosis, admission=decision, receipt=ref,
                                   counts=counts, before=before, after=after, planner_proposals=proposals,
                                   model_receipts=replies, run_id=packet['run_id'], evidence=packet))
    assert evidence(case, env) == packet
    assert before == after == {'planner_activations': 0, 'cc_requests_or_jobs': 0}
    assert proposals == 0 and decision['status'] == 'no_attempt'
    assert replies >= 3 and diagnosis['owner'] == fault and diagnosis['next_check'].strip()
    cited = {r['kind'] for r in packet['run'] if r['id'] in diagnosis['citations']}
    boundaries = {'planner': {'accepted_plan_ir', 'accepted_graph'}, 'cc': {'capsule_call_output'},
                  'scheduler': {'scheduler_component_boundary'}}
    assert cited & boundaries[fault], (fault, cited)
    assert any('#L' in citation for citation in diagnosis['citations'])


if __name__ == '__main__':
    seed(Path.cwd(), sys.argv[1])
