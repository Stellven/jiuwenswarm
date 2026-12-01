"""Exercise the declared native binding with the actor's product and a planted fault."""
import copy
import json
import os
from pathlib import Path
import subprocess
import sys

import pytest
import yaml

from jiuwenswarm.factory.node_check import assess, ExecutionError

CCS = Path(__file__).resolve().parents[2] / 'jiuwenswarm/factory/ccs'


def call(capsule, operation, inputs, store=None):
    folder = CCS / capsule
    decl = yaml.safe_load((folder / 'cc.yaml').read_text())
    cap = decl['capabilities'][operation]
    command = decl['bindings'][cap.get('using', 'default')]['command']
    env = dict(os.environ)
    if store:
        env.update(FACTORY_HOME=str(store.home), FACTORY_TASK_ID='t')
    proc = subprocess.run([arg.replace('{bundle}', str(folder)).replace('{python}', sys.executable)
                           for arg in command], input=json.dumps(dict(capability=operation, inputs=inputs)),
                          capture_output=True, text=True, env=env, timeout=30, check=True)
    response = json.loads(proc.stdout)
    assert response['outcome'] == 'ok', response
    return response['outputs']


def exercise(store, cc, operation, source, product, path, fault, rule):
    packet = dict(operation=operation, source=source, product=product)
    def run():
        return call(cc, 'check', packet, store)
    good = run()
    assert assess(dict(state='succeeded', outputs=good), 'native CC execution')[0], good
    packet['product'] = copy.deepcopy(product)
    parent = packet['product']
    for key in path[:-1]:
        parent = parent[key]
    assert parent[path[-1]] != fault
    parent[path[-1]] = fault
    bad = run()
    assert bad['done'] is False and [(r['name'], r['status']) for r in bad['checks']] == [(rule, 'fail')], bad
    del packet['source']
    with pytest.raises(ExecutionError, match='source'):
        assess(dict(state='succeeded', outputs=run()), None)


@pytest.mark.parametrize('cc,operation,path,fault,rule', [
    ('cc_workflow_lab','analyze_receipts',['result','call_count'],0,'package_failures'),
    ('numerical_investigation_lab','first_divergence',['result','first_different_index'],99,'common_history'),
    ('expert_cache_lab','replay',['result','peak_resident_bytes'],10**20,'capacity_and_trace'),
    ('expert_weight_residency','plan',['result','selected',0,'training_demands'],999,'training_manifest'),
    ('expert_weight_streaming','ranges',['result','ranges',0,'offset'],0,'packed_ranges'),
    ('heterogeneous_placement_lab','overlap_schedule',['result','events',0,'compute_start_ms'],-1,'transfer_dependencies'),
    ('precision_lab','evaluate',['result','exact_equal'],True,'exact_and_approximate'),
    ('ssd_streaming_lab','read_fixture',['result','hex_data'],[],'fixture_slices'),
    ('methodology_transfer_lab','analyze_abba',['result','combined_ratio'],999,'matched_cells'),
    ('strata_prefill_chunk','coverage',['analysis','predicted_changed_chunk_count_cases'],1,'chunk_counts'),
    ('strata_verified_drafting','apply',['profile','environment','STRATA_DS4_REUSE'],'1','single_drafting_change'),
])
def test_reference_product(store, cc, operation, path, fault, rule):
    folder = CCS / cc
    if cc.startswith('expert_weight_'):
        source = {'inputs': json.loads((folder / 'fixtures/example.json').read_text())}
    elif cc == 'strata_prefill_chunk':
        source = dict(prompt_lengths=[1], baseline_chunk=256, candidate_chunk=512)
    elif cc == 'strata_verified_drafting':
        from test_strata_components import profile
        source = dict(base_profile=profile(), enabled=True)
    else:
        source = json.loads((folder / 'EXAMPLES.json').read_text())[operation]
    product = call(cc, operation, source, store)
    exercise(store, cc, operation, source, product, path, fault, rule)


@pytest.mark.parametrize('cc,operation,path,fault,rule', [
    ('methodology_diagnosis','diagnose',['analysis','failure_count'],0,'retained_outcomes'),
    ('methodology_ablation','ablation',['analysis','maximum_changed_variables'],2,'single_variable'),
    ('methodology_followup','followup',['analysis','requires_operator_admission'],False,'proposal_status'),
    ('methodology_out_of_core','cache_protocol',['analysis','phases',0,'description'],'Proven cold SSD','cache_controls'),
])
def test_methodology_product(store, cc, operation, path, fault, rule):
    store.append_observation('t', dict(obs_id='report', values={'status':'failed','error':'collector died'}))
    source = dict(evidence_ids=['report'])
    exercise(store, cc, operation, source, call(cc, operation, source, store), path, fault, rule)


def test_branch_workbench(store):
    product = call('branch_workbench','status',{},store)
    exercise(store,'branch_workbench','status',{},product,['analysis','remaining','cpu_seconds'],999,'branch_allocation')


def test_engine_factory_loop(store):
    cycle = dict(number=1,event=2,cycle_id='cycle',attempt_id='original',state='submitted')
    store.append_observation('t', dict(kind='factory_loop',obs_id='loop:1:2',values=dict(event='submitted',cycle=cycle)))
    exercise(store,'engine_factory_loop','execute',{'cycle_id':'cycle'},{'result':cycle},
             ['result','attempt_id'],'second','cycle_identity')


def test_evidence(store):
    source = dict(id='observation')
    store.append_observation('t',dict(obs_id='observation',values=dict(samples=2)))
    exercise(store,'evidence','read',source,call('evidence','read',source,store),['record','task_id'],'other','scoped_record')


def test_evidence_digest_lab(store):
    source = dict(sources=[dict(artifact_id='data',pointers=['/n'])])
    store.put_artifact('t','data',b'{"n":1}','application/json',None)
    exercise(store,'evidence_digest_lab','project',source,call('evidence_digest_lab','project',source,store),
             ['result','sources',0,'selections',0,'value'],'1','typed_projection')


def test_deep_profile(store):
    source = dict(artifacts={'stderr':'log'})
    store.put_artifact('t','log',b'no measured counters','text/plain',None)
    product = call('deep_profile','analyze',source,store)
    exercise(store,'deep_profile','analyze',source,product,['analysis','expert_prediction','demand_wait_ms'],0,'source_counters')


def test_expert_prediction(store):
    from test_expert_prediction import event
    trace = dict(schema_version=1, origin='synthetic',requests=[
        dict(request_id='a',split='train',events=[event(0,1,10,1)]),
        dict(request_id='b',split='test',events=[event(0,20,30,1,[dict(expert=1,bytes=100,ready_ns=31)])])])
    store.put_artifact('t','trace',json.dumps(trace).encode(),'application/json',None)
    source = dict(artifact_id='trace',k=1)
    exercise(store,'expert_prediction','evaluate',source,call('expert_prediction','evaluate',source,store),
             ['analysis','policies','observed','timely_coverage_at_k'],1,'ready_at_demand')


def test_methodology_hypothesis(store):
    from test_hypotheses import hypothesis
    store.append_observation('t',dict(obs_id='trace-one',values={'wait_ms':7}))
    source = dict(hypothesis_id='read_depth',hypothesis=hypothesis())
    exercise(store,'methodology_hypothesis','propose',source,call('methodology_hypothesis','propose',source,store),
             ['proposal','citations_unverified'],False,'immutable_proposal')


def attempt(store, request, state):
    record = store.create_attempt('t',dict(attempt_id='run',kind='lab',idem_key='once',fingerprint='key',request=request))
    if state != 'queued':
        store.transition_attempt('t','run','running')
        store.transition_attempt('t','run',state)
    return record


@pytest.mark.parametrize('cc,op',[('lab_client','result'),('lab_lifecycle','status')])
def test_attempt_product(store,cc,op):
    attempt(store,{'adapter':'strata-v1'},'queued')
    result = dict(attempt_id='run',state='queued',execution_outcome='upload_pending',result_refs=[],evidence_refs=[],evaluation=None)
    product, path = (dict(analysis=result),['analysis','execution_outcome']) if cc=='lab_lifecycle' else (result,['execution_outcome'])
    exercise(store,cc,op,{'attempt_id':'run'},product,path,'ok','owned_attempt_result')


def test_standard_benchmark(store):
    from jiuwenswarm.factory.benchmark import ADAPTERS
    attempt(store,{'adapter':sorted(ADAPTERS)[0]},'failed')
    analysis = dict(verdict='inconclusive',execution_complete=False,error='missing arm')
    store.append_observation('t',dict(obs_id='run:observation',kind='lab_result',values=analysis,host_run=dict(attempt_id='run')))
    product = dict(result=dict(attempt_id='run',state='failed',analysis=analysis))
    exercise(store,'standard_benchmark','result',{'attempt_id':'run'},product,['result','analysis','execution_complete'],True,'complete_arm_coverage')


def test_lab_manager(store):
    blob = store.put_artifact('t','report-file',b'result','text/plain',None)
    report = dict(request_id='req',valid=True,problems=[],files=[dict(artifact_id='report-file',sha256=blob['sha256'])])
    store.append_observation('t',dict(obs_id='req:report',kind='lab_report',source_artifacts=['report-file'],values=report))
    product = dict(result=dict(request_id='req',state='reported',evidence_id='req:report',valid=True,problems=[],report=report))
    exercise(store,'lab_manager','report',{'request_id':'req'},product,['result','report','files',0,'sha256'],'0'*64,'report_file_digests')


def test_methodology_ab(store):
    material = dict(engagement_checks=[dict(id='activated',source='stderr')])
    attempt(store,dict(mode='ab',component='fill',component_material=material,spec=dict(rounds=1)),'succeeded')
    store.append_observation('t',dict(obs_id='run:observation',kind='ab_result',values=dict(
        component='fill',gate='improved',ratio=1.2,engagement=[],acceptance={'verdict':'reject'})))
    store.add_evaluation('t',dict(eval_id='run:evaluation',contract_id='c',contract_version='1',contract={},
        inputs={},execution_outcome='ok',correctness='pass',evidence_completeness='complete'))
    good = dict(component='fill',decision='revert',reason='missing engagement')
    exercise(store,'methodology_ab','decision',{'attempt_id':'run'},good,['decision'],'keep_component','keep_engagement')
