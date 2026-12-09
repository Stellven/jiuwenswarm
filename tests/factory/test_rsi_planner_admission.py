"""Local compiler admission through the Studio entry point. Real TLC with a fixed model reply."""
import asyncio
import difflib
import json
from pathlib import Path
import shutil
import sqlite3
import subprocess
import sys

import pytest

from jiuwenswarm.factory import ai_planner, extensions, node_contract, planner_versions, scheduler, scheduler_handoff
from jiuwenswarm.factory import taskgraph, tla_check
from jiuwenswarm.factory.store import Store
from jiuwenswarm.gateway.channel_manager.web.factory_planner_http import FactoryPlannerService
from test_planner_bugfixes import _pure_build_contract


def test_registry_rejects_stale_activation_and_conflicting_retry(tmp_path):
    v = planner_versions
    v.initialize(tmp_path)
    first = v.activate(tmp_path, (0, v.BUILTIN), b'one', 'r1')
    assert v.activate(tmp_path, (0, v.BUILTIN), b'one', 'r1') == first
    with pytest.raises(ValueError, match='changed'):
        v.activate(tmp_path, (0, v.BUILTIN), b'two', 'r2')
    assert v.source_for(tmp_path, first[1]) == b'one'
    back = v.activate(tmp_path, first, None, 'back', rollback=True)
    with pytest.raises(ValueError, match='rolled back'):
        v.activate(tmp_path, back, b'one', 'r3')
    assert v.head(tmp_path) == (2, v.BUILTIN)


def make_plan(root, label, conflicting_limits):
    doc = _pure_build_contract(contract_id='local-planner-'+label, model_name=label+'-GGUF',
                               request_text='Build a pinned stock image for '+label+' and deliver its reference.')
    deliver = dict(id='deliver', kind='deliver', objective='Deliver the pinned image.', depends_on=['build_candidate'])
    ir = {'format':'factory.plan-ir/1', 'preflight':[], 'steps':[
        dict(id='build_candidate',kind='build',objective='Build the pinned image.',depends_on=[]), deliver]}
    if conflicting_limits:
        deliver['limits'] = {'turns':4}
        ir['limits'] = {'deliver':{'turns':8}}

    async def invoke(prompt, system):
        return {'text':json.dumps(ir), 'identity':{'effective':'recorded-test-reply'}}

    async def launch():
        service = FactoryPlannerService(root=root, intent_root=root/'intent', invoke=invoke)
        plan_id = service.start({'requirements':doc})['id']
        await service.active[plan_id]
        folder = root / plan_id
        assert json.loads((folder/'status.json').read_text())['state'] == 'succeeded'
        return folder
    return asyncio.run(launch())


def trial_helper():
    import runpy
    adapter = Path(__file__).resolve().parents[2] / 'packages/software-factory-rsi/integrations/m2'
    return runpy.run_path(str(adapter/'planner_trial.py'))


def test_scheduler_dependency_correction_uses_committed_graph_history():
    extract = trial_helper()['dependency_correction']
    nodes = [dict(node_id=key, kind='build', title=key) for key in ('first', 'second')]
    row = dict(node_id='second', depends_on=['first'])
    reason = 'Use the first build output in the second build.'
    change = dict(row, action='update', reason=reason, state='proposed', unfinalize=True)
    seed = dict(rev=1, parent_rev=0, decision_rev=0, origin='seed', patch=dict(add=nodes))
    revision = dict(rev=2, parent_rev=1, decision_rev=0, origin='operator', patch=dict(revise=[change]))
    with sqlite3.connect(':memory:') as db:
        db.execute('CREATE TABLE tasks(task_id, component_cc)')
        db.execute("INSERT INTO tasks VALUES('task', '')")
        db.execute('CREATE TABLE observations(task_id, kind, "values")')
        db.executemany("INSERT INTO observations VALUES('task', 'taskgraph_patch', ?)",
                       [(json.dumps(entry),) for entry in (seed, revision)])
        request = dict(request_id='request', reason=reason, evidence_ids=['record'], plan_patch=dict(update=[row]))
        result = dict(observation_id='result', applied_patch=dict(revision, observation_id='patch'))
        target = extract(db, 'task', request, result)
        assert target['previous'] == dict(depends_on=[])
        assert target['expected'] == dict(depends_on=['first'])
        assert extract(db, 'task', request, {}) is None


def test_diagnosis_task_projection_preserves_requirements_and_bounds_exposure():
    project = trial_helper()['task_input_evidence']
    task = _pure_build_contract(contract_id='accepted', model_name='subject', request_text='Build the engine.')
    task['workspace_resources'] = {'documents':[{'id':'private-attachment'}]}
    task['subject']['engine']['private_note'] = 'internal deployment metadata'
    task['subject']['model']['profile'] = {'checkpoint_format':'gguf', 'api_key':'hidden material'}
    result = project(task, 'a' * 64)
    assert result['subject']['engine']['revision'] == task['subject']['engine']['revision']
    assert [o['statement'] for o in result['obligations']] == [o['statement'] for o in task['obligations']]
    for field in ('objective', 'scope', 'measurement', 'execution_constraints'):
        assert result[field] == task[field]
    assert 'requirements' not in result and 'private_note' not in result['subject']['engine']
    assert 'workspace_resources' not in result and 'hidden material' not in json.dumps(result)
    assert result['subject']['model']['profile']['checkpoint_format'] == 'gguf'
    assert project(dict(objective='build', requirements=['retain the receipt']), 'b' * 64)['requirements'] == [
        'retain the receipt']
    task['subject']['engine']['repository'] = 'https://user:password@example.org/engine'
    with pytest.raises(ValueError, match='credential-bearing locator'):
        project(task, 'c' * 64)
    del task['subject']['engine']['repository']
    task['obligations'][-1]['statement'] = 'x' * 32768
    with pytest.raises(ValueError, match='32 KiB'):
        project(task, 'c' * 64)


@pytest.mark.skipif(not shutil.which('bwrap'), reason='The accepted planner handoff requires Linux bubblewrap')
def test_uncorrected_component_evidence_comes_from_the_host(tmp_path):
    from jiuwenswarm.ccv2.ccv2 import Host
    from jiuwenswarm.factory import run_record

    folder = make_plan(tmp_path/'plans', 'boundary', False)
    home = tmp_path/'scheduler'
    handoff = scheduler_handoff.ingest_graph_for_scheduler(folder/'graph.json', home, mode='rehearse')
    task = handoff['task_id']
    node = 'build_candidate'
    packet = dict(defect=dict(home=str(home), planner_root=str(folder.parent), run_id=handoff['run_id']))
    run = trial_helper()['run']
    with Store(home) as store:
        agent = store.scoped(task)
        agent.append_observation(task, dict(kind='node_dispatch_binding', values=dict(
            node_id=node, outputs={'success':True}, producer='unverified')))
        agent.append_observation(task, dict(kind=run_record.BOUNDARY_KIND, values=dict(
            node_id=node, next_work={'to_finalize':[]})))
        ambiguous = run(packet, 'diagnosis-evidence')
        assert ambiguous['gap'] and not any('producer' in row for row in ambiguous['run'])
        package = tmp_path/'counter'
        package.mkdir()
        (package/'cc.yaml').write_text(json.dumps({
            'cc':'2', 'id':'factory.counter', 'version':'1.0.0',
            'bindings':{'default':{'kind':'native','command':['{python}','{bundle}/run.py']}},
            'capabilities':{'count':{'does':'Count input records', 'takes':{'items':'json'},
                                      'gives':{'count':'json'}, 'changes':['process.exec']}}}))
        (package/'run.py').write_text("import json,sys\nn=len(json.load(sys.stdin)['inputs']['items'])\n"
                                     "print(json.dumps({'outcome':'ok','outputs':{'count':n}}))")
        host = Host(home/'ccstore')
        release = host.prepare(package)
        call = host.call(release, 'count', {'items':[2,7,8]}, key=run_record.component_call_key(task,node),
                         grants=['process.exec'])
        assert call['state'] == 'succeeded'
        with pytest.raises(ValueError, match='not issued for this task and node'):
            run_record.retain_component_boundary(store, task, node_id='deliver', call_id=call['call'])
        receipt = run_record.retain_component_boundary(store, task, node_id=node, call_id=call['call'])
    extracted = run(packet, 'diagnosis-evidence')
    assert not extracted['gap'] and extracted['correction_id'] is None
    rows = {row['id']:row for row in extracted['run']}
    accepted = next(row for row in rows.values() if row.get('kind') == 'accepted_task_input')
    assert accepted['subject']['engine']['revision'] and accepted['obligations'][0]['statement']
    actual = rows['cc-call/' + call['call']]
    assert (actual['producer'], actual['release'], actual['inputs'], actual['outputs']) == (
        'factory.counter', release, {'items':[2,7,8]}, {'count':3})
    assert rows['observation/' + receipt['obs_id']]['next_work']==receipt['next_work']
    assert receipt['next_work']['to_finalize'] and node in receipt['graph']['ready_frontier']
    assert all(row.get('kind')!='node_dispatch_binding' for row in rows.values())
    file = home/'ccstore'/'attempts'/call['call']/'receipt.json'
    changed = json.loads(file.read_bytes())
    changed['outputs']['count'] += 1
    file.write_text(json.dumps(changed))
    with pytest.raises(ValueError, match='persisted host request or receipt'):
        run(packet, 'diagnosis-evidence')


@pytest.mark.skipif(not shutil.which('bwrap'), reason='PC compiler isolation requires Linux bubblewrap')
@pytest.mark.parametrize('proposal', ['pinned_commit', 'recorded_model_reply'])
def test_local_comparison_admission_studio_pin_and_rollback(tmp_path, monkeypatch, proposal):
    tla_check.tools()
    trial = trial_helper()
    releases = tmp_path/'releases'
    monkeypatch.setenv('FACTORY_PLANNER_RELEASES', str(releases))
    planner_versions.initialize(releases)
    cases = {}
    for role in ('defect', 'control'):
        folder = make_plan(tmp_path/'plans',role,role=='defect')
        home = tmp_path/role
        handoff = scheduler_handoff.ingest_graph_for_scheduler(folder/'graph.json',home,mode='rehearse')
        cases[role] = dict(home=str(home), planner_root=str(folder.parent), run_id=handoff['run_id'])
        if role == 'defect':
            defect = handoff
            old_plan = folder

    record_correction(defect, Path(cases['defect']['home']), 8, 4)
    parent = trial['run'](cases,'inspect')
    assert parent['status'] == 'reproduced'
    source = parent['source']
    old = '                    values[field] = value'
    assert source.count(old) == 1
    candidate = source.replace(old, '                    values[field] = min(values.get(field, value), value)').encode()
    with pytest.raises(ValueError, match='trusted planner proposal'):
        trial['run'](dict(cases, expected_identity=parent['identity'], attempt_id='unverified'), 'compare', candidate)
    checkout = tmp_path/'checkout'
    target = checkout/planner_versions.SOURCE_PATH
    target.parent.mkdir(parents=True)
    target.write_text(source)
    def git(*args):
        return subprocess.check_output(['git', '-C', str(checkout), *args], text=True).strip()
    paths = [planner_versions.SOURCE_PATH, 'jiuwenswarm/factory/scheduler.py', 'jiuwenswarm/ccv2/ccv2.py']
    repo = Path(__file__).resolve().parents[2]
    for name in paths[1:]:
        (checkout/name).parent.mkdir(parents=True, exist_ok=True)
        shutil.copyfile(repo/name, checkout/name)
    git('init', '--quiet')
    git('config', 'core.autocrlf', 'false')
    git('add', '--', *paths)
    commit = ('-c','user.name=Trial','-c','user.email=trial@localhost','commit','--quiet','-m')
    git(*commit, 'Archived compiler')
    run_id = cases['defect']['run_id']
    binding = dict(run_id=run_id, revision=git('rev-parse','HEAD'),
                   files={name: planner_versions.sha((checkout/name).read_bytes()) for name in paths})
    target.write_bytes(candidate)
    git('add', '--', planner_versions.SOURCE_PATH)
    git(*commit, 'Test candidate')
    settings = dict(cases, python=sys.executable, factory_path=str(checkout), component_sources={run_id: binding},
                    limits=dict(per_case=1, per_day=1, timeout_ms=60000, context_bytes=240000))
    if proposal == 'pinned_commit':
        install_recorded_proposer(tmp_path, monkeypatch, source, candidate.decode(), owner='scheduler')
        declined, events = service_tick(settings, tmp_path/'different-owner')
        assert declined['status'] == 'no_attempt' and declined['unavailable'][0]['owner'] == 'scheduler'
        assert 'planner_trial_reserved' not in events and 'planner_change_proposed' not in events
        install_recorded_proposer(tmp_path, monkeypatch, source, candidate.decode())
        settings.update(candidate_checkout=str(checkout), candidate_revision=git('rev-parse','HEAD'))
    else:
        settings['limits'].update(per_case=None, per_day=None)
        first_edit = source.replace(old, old + '  # Retain the declared limit.')
        install_recorded_proposer(tmp_path, monkeypatch, source, first_edit)
        rejected, _ = service_tick(settings, tmp_path/'journal')
        assert rejected['status'] == 'rejected'
        paused, _ = service_tick(settings, tmp_path/'journal', decision={'limit': 1})
        assert paused['status'] == 'no_attempt'
        install_recorded_proposer(tmp_path, monkeypatch, first_edit, candidate.decode())
    decision = {'limit': None} if proposal == 'recorded_model_reply' else None
    result, events = service_tick(settings, tmp_path/'journal', decision=decision)
    assert result['status'] == 'admitted', result
    assert result['diagnosis_ref'] == result['proposal']['diagnosis_ref']
    assert result['proposal']['parent'] == parent['identity']['head']
    assert events[-4:] == ['planner_trial_reserved','planner_change_proposed','planner_trial_finished','planner_factory_activation']
    assert events.count('planner_trial_reserved') == (2 if proposal == 'recorded_model_reply' else 1)
    repeat, repeated_events = service_tick(settings, tmp_path/'journal')
    assert repeat['status'] == 'no_attempt'
    assert repeated_events == events
    new = make_plan(tmp_path/'plans','defect',True)
    graph = json.loads((new/'graph.json').read_bytes())
    assert graph['compiler_version'] == planner_versions.sha(candidate)
    assert json.loads((old_plan/'graph.json').read_bytes())['compiler_version']==planner_versions.BUILTIN
    new_home = tmp_path/'after'
    handoff = scheduler_handoff.ingest_graph_for_scheduler(new/'graph.json',new_home,mode='rehearse')
    assert json.loads((new_home/'planner_handoff'/'metadata.json').read_bytes())['compiler_version'] == graph['compiler_version']
    record_correction(handoff, new_home, 4, 8)
    settings['defect'] = dict(home=str(new_home), planner_root=str(new.parent), run_id=handoff['run_id'])
    rollback, events = service_tick(settings, tmp_path/'journal')
    assert rollback['status'] == 'rolled_back'
    assert rollback['head'][1]==planner_versions.BUILTIN
    assert events.count('planner_factory_activation') == 2
    assert planner_versions.source_for(releases,graph['compiler_version'])==candidate


def install_recorded_proposer(directory, monkeypatch, source, candidate, owner='planner'):
    path = planner_versions.SOURCE_PATH
    patch = ''.join(difflib.unified_diff(source.splitlines(True), candidate.splitlines(True),
                                         fromfile='a/'+path, tofile='b/'+path))
    proposal = dict(hypothesis='The global limit overwrites the step limit.',
                    prediction='Select the tighter declared ceiling.',
                    disproved_if='The corrected graph still permits eight turns.',
                    patch=f'diff --git a/{path} b/{path}\n'+patch)
    reply = dict(type='item.completed', item=dict(type='agent_message', text=json.dumps(proposal)))
    usage = dict(type='turn.completed', usage=dict(input_tokens=10, cached_input_tokens=0, output_tokens=5))
    executable = directory/'recorded-codex'
    executable.write_text(
        '#!'+sys.executable+'\nimport json, sys\n'
        "if sys.argv[1:] == ['login', 'status']:\n    print('Logged in using ChatGPT')\n"
        "else:\n    prompt = json.load(sys.stdin)\n"
        "    if 'role' in prompt:\n"
        "        ids = [r['id'] for r in prompt['evidence']]\n"
        "        result = dict(finding='Limit compiled incorrectly', citations=ids[:1], gap='')\n"
        f"        if prompt['role']=='lead': result.update(owner={owner!r}, alternative='Dispatch used the compiled limit.',"
        " next_check='Replay limits.', citations=[ids[0],ids[-1]])\n"
        "        print(json.dumps(dict(type='item.completed',item=dict(type='agent_message',text=json.dumps(result)))))\n"
        "    else:\n        assert prompt['planning_inputs']['ir'] and prompt['diagnosis']['owner']=='planner'\n"
        '        print('+repr(json.dumps(reply))+')\n    print('+repr(json.dumps(usage))+')\n')
    executable.chmod(0o700)
    monkeypatch.setenv('RSI_CODEX_BIN', str(executable))
    monkeypatch.setenv('RSI_DIAGNOSIS_MODEL', 'fixture')
    monkeypatch.setenv('RSI_DIAGNOSIS_MODEL_REVISION', 'recorded-model-v1')


def service_tick(settings, workspace, decision=None):
    package = Path(__file__).resolve().parents[2] / 'packages/software-factory-rsi'
    script = """
        import {Store} from './rsi/store/index.js';
        import {tick} from './operations/planner-admission.mjs';
        import {Controller} from './rsi/core/index.js';
        import {createRecord} from './rsi/records/index.js';
        import {loadProfile} from './rsi/profiles/index.js';
        import {grantAllowance} from './operations/set_allowance.mjs';
        import {setPlannerIterationLimit} from './operations/orchestrator.mjs';
        import {readFileSync} from 'node:fs';
        process.env.RSI_OPERATIONS_DIR=process.argv[1];
        // The Python activation process resolves the same operator-owned journal as the timer.
        const store = new Store(process.argv[1]+'/controller');
        if (!store.events({type:'workspace_config'}).length)
          store.appendEvent('workspace_config',{factoryId:'factory'});
        try {
          const {settings,decision} = JSON.parse(readFileSync(0, 'utf8'));
          if (decision) {
            const key = store.events({type:'planner_trial_reserved'}).at(-1).payload.key;
            setPlannerIterationLimit({store,factoryId:'factory',now:Date.now},
              {key,reason:'Exercise the per-case orchestration decision',...decision});
          }
          const config={profile:loadProfile(),factoryPath:settings.factory_path,skillRelease:'3'};
          const controller=new Controller({store,factoryId:'factory',profile:config.profile});
          if (!controller.status().budget) grantAllowance(controller,{tokens:150000,days:1,expected:null},{startDiagnosis:true});
          if (!store.events({type:'map_published'}).length) {
            const ref=store.put(createRecord({kind:'factory_map_snapshot',factory_id:'factory',
              payload:{sources:[],findings:[],readiness:[],mapping:[],gaps:[]}}));
            store.appendEvent('map_published',{ref});
          }
          const result = await tick(settings, store, 'factory',{controller,config});
          console.log(JSON.stringify([result, store.events().map(e=>e.type)]));
        } finally {store.close();}
    """
    return json.loads(subprocess.check_output(['node','--input-type=module','-e',script,str(workspace)],
                      cwd=package, input=json.dumps(dict(settings=settings, decision=decision)), text=True))


def record_correction(defect, home, before, after):
    directory = home/'planner_handoff'/'revisions'
    directory.mkdir()
    revision = f'turn-ceiling-{after}'
    contract = json.loads((directory.parent/'contract.json').read_bytes())
    contract['version'] += 1
    target = next(n for n in node_contract.from_contract(contract)['nodes'] if n['node_id']=='deliver')
    assert target['node_limits']['turns'] == before
    target['node_limits']['turns'] = after
    data = json.dumps(contract).encode()
    (directory/(revision+'.json')).write_bytes(data)
    extensions.register_contract_dir(directory)
    store = Store(home)
    try:
        task = defect['task_id']
        reason = f'Use the declared turn ceiling of {after} for this delivery.'
        request = scheduler.host_record(store,task,'replan_request',dict(node_id='deliver',reason=reason,
            evidence_ids=[defect['planner_handoff_receipt']]),by='scheduler-agent',
            module='jiuwenswarm.factory.scheduler_actions',limitations='Test scheduler correction')
        patch = taskgraph.operator_revise(store,task,reason,contract_revision=revision)
        scheduler.host_record(store,task,'replan_result',dict(request_id=request['obs_id'],outcome='revised',
            graph_rev=patch['graph_rev'],contract_revision=revision),by='controller',
            module='jiuwenswarm.factory.scheduler_actions',limitations='Result of actual revision')
        store.put_artifact(task,'release-contract:'+planner_versions.sha(data),data,'application/json',None)
    finally:
        store.close()
