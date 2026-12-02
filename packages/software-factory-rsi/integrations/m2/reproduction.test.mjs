import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Controller } from '../../rsi/core/index.js';
import { createRecord, digest } from '../../rsi/records/index.js';
import { Store } from '../../rsi/store/index.js';
import { comparisonKey, evaluateOpportunity } from '../../rsi/workflow/evidence.js';
import { runLoop } from '../../rsi/workflow/index.js';

const cost = {spark_time_h:1, tokens:2, model_calls:0, hidden_loop_queries:0};
const deadline = '2099-01-01T00:00:00Z';

function fixture(t) {
  const directory = mkdtempSync(join(tmpdir(), 'm2-reproduction-'));
  let store;
  const profile = {opportunity:{min_runs:3,min_distinct_tasks:2,headroom_minimum:0.1},workflow:{max_cycles:1},
    ledger:{retirement_window_sessions:3}};
  const client = database => new Controller({store:database,profile,factoryId:'factory'});
  const reopen = () => {
    store?.close();
    store = new Store(directory);
    return client(store);
  };
  t.after(() => { store.close(); rmSync(directory,{recursive:true,force:true}); });
  const controller = reopen();
  controller.setBudget({id:'grant',spark_time_h:2,tokens:100,model_calls:10,
    hidden_loop_queries:{per_session:0,lifetime:0},concurrent_sessions:1,improver_share:0,
    autonomy_level_ceiling:'A1',expires_at:deadline},{role:'human'});
  const put = (id,kind,payload,refs=[],role='controller') => store.put(createRecord({id,kind,payload,refs,
    factory_id:'factory',producer:{role,skills:[],models:[]}}));
  const artifact = (name,content,refs) => put(name,'artifact',{artifact_type:name,content},refs);
  const mapRef = put('map','factory_map_snapshot',{sources:[],findings:[],readiness:[],mapping:[],gaps:[]});
  const adapterRef = artifact('adapter',{version:'fixture/1'});
  const environmentRef = artifact('m2_measurement_environment',{hardware:'fixture'});
  controller.setReadiness('read_runs','verified',{map_ref:mapRef});
  controller.setReadiness('submit_lab_experiment','verified',{map_ref:mapRef,adapter_ref:adapterRef,environment_ref:environmentRef});
  controller.advanceAutonomy('A1',{mapRef});
  const targetRef = put('target','target',{object_id:'diagnostic-target',scope:'factory',mutable_paths:[],
    protected_paths:['source'],effect_class:'read_only',target_kind:'cc'});
  const metric = {quantity:'ttft',unit:'ms',boundary:'engine',aggregation:'mean',direction:'lower',
    status:'measured',value:20,conditions:{workload:'fixed',protocol:'bench',hardware:'fixture',model:'small'}};
  const profileRef = artifact('m2_opportunity_profile',{parent_ref:targetRef,headroom_minimum:0.1,
    mandatory_checks:[{test_id:'test',check:'output'}]},[targetRef]);
  const candidate = {target_ref:targetRef,environment_ref:environmentRef,profile_ref:profileRef,
    metric,baseline:{...metric,value:10},symptom:'slow first token',runs:['run-1','run-2','run-3'],
    tasks:['task-1','task-2'],evidence_refs:[],trigger:'rsi_selected',status:'candidate'};
  candidate.key = comparisonKey(candidate,candidate);
  candidate.id = `opportunity/${digest(candidate.key)}`;
  const budgetRef = controller.status().budgetRef;
  const candidateRef = artifact('m2_opportunity_assessment',evaluateOpportunity(candidate,{
    budget:{state:controller.status(),now:controller.now(),diagnosisCost:cost,sessionCost:cost},
  },profile),[targetRef,profileRef,environmentRef,budgetRef]);
  const session = {targetRef,profileRef,mapRef,adapterRef,policyRef:artifact('policy',{}),
    improverRefs:[artifact('skill',{})]};
  const inputsRef = artifact('m2_approved_development_inputs',{workload:'fixed',task_id:'held-out'});
  const plan = {candidate_ref:candidateRef,budget_ref:budgetRef,
    parent_ref:session.targetRef,profile_ref:session.profileRef,environment_ref:candidate.environment_ref,
    inputs_ref:inputsRef,producer:{task_id:'held-out',package_id:'bench-package',run_id:'reproduction-1'},
    diagnosis_cost:cost,session_cost:cost,deadline};
  const pins = [candidateRef,budgetRef,session.targetRef,session.profileRef,candidate.environment_ref,inputsRef];
  const planRef = artifact('m2_reproduction_plan',plan,pins);
  const proof = symptom => put('reproduction-proof','artifact',{
    artifact_type:'rsi_opportunity_reproduction',content:{candidate_id:candidate.id,comparison_key:candidate.key,
      run_id:plan.producer.run_id,parent_ref:session.targetRef,environment_ref:candidate.environment_ref,
      inputs_ref:inputsRef,inputs_approved:true,symptom_reproduced:symptom,headroom:symptom?0.5:null,
      parent_mandatory_passed:true},
  },[plan.parent_ref,plan.environment_ref,plan.inputs_ref],'lab');
  return {controller,reopen,peer:()=>client(store),put,artifact,candidateRef,session,budgetRef,candidate,
    plan,planRef,pins,proof};
}

const receipt = (intent,status,job_id='factory-job-1') => ({...intent.request,adapter_version:intent.adapter_version,
  arguments_used:intent.request,status,job_id});

test('lost Lab acknowledgement survives restart with one job and one budget reservation', async t => {
  const {submitReproduction,pollReproduction} = await import('./reproduction.js');
  const {controller,reopen,candidateRef,session,planRef} = fixture(t);
  const jobs = new Map();
  let submissions = 0;
  let lookups = 0;
  const bridge = {
    jobId:()=> 'factory-job-1',
    async submit(intent) {
      submissions++;
      assert.deepEqual(controller.status().budget.spent,cost);
      assert.deepEqual(controller.status().operations[intent.key].request,intent.request);
      jobs.set(intent.key,receipt(intent,'running'));
      throw new Error('acknowledgement lost');
    },
    async lookup(intent) {
      lookups++;
      return {idempotency_key:intent.key,state:'found',receipt:jobs.get(intent.key)};
    },
  };
  const reportReader = async () => assert.fail('A running job does not have a finished report');
  const dropped = await submitReproduction({controller,candidateRef,planRef,session,bridge,reportReader});
  assert.equal(dropped.status,'outcome_unknown');
  assert.equal(dropped.job_id,'factory-job-1');
  const recovered = reopen();
  const polled = await pollReproduction({controller:recovered,key:dropped.key,bridge,reportReader});
  assert.equal(polled.status,'running');
  assert.equal(polled.job_id,'factory-job-1');
  assert.deepEqual(recovered.status().budget.spent,cost);
  assert.equal(recovered.store.events({type:'operation_intent'}).length,1);
  assert.equal(submissions,1);
  assert.equal(lookups,1);
});

test('replay requires authoritative lookup and reuses the pinned request without reserving twice', async t => {
  const {submitReproduction,pollReproduction,listReproductions} = await import('./reproduction.js');
  const {controller,reopen,candidateRef,session,planRef,plan,pins,put} = fixture(t);
  let lookupState = {state:'not_found',authoritative:true,deduplication_supported:false};
  const sent = [];
  const bridge = {
    async submit(intent) {
      sent.push(intent.request);
      if (sent.length===1) throw new Error('network outage before delivery');
      return receipt(intent,'running');
    },
    async lookup(intent) { return {idempotency_key:intent.key,...lookupState}; },
  };
  const {key} = await submitReproduction({controller,candidateRef,planRef,session,bridge});
  const recovered = reopen();
  const different = put('changed-plan','artifact',{artifact_type:'m2_reproduction_plan',content:{...plan,
    producer:{...plan.producer,package_id:'another-package'}}},pins);
  await assert.rejects(submitReproduction({controller:recovered,candidateRef,planRef:different,session,bridge}),
    {code:'REPRODUCTION_IN_PROGRESS'});
  assert.equal((await pollReproduction({controller:recovered,key,bridge})).status,'outcome_unknown');
  assert.equal(sent.length,1);
  const pauseReason = listReproductions(recovered)[0].reason;
  assert.match(pauseReason,/remains unknown/);
  const noteCount = recovered.store.events({type:'controller_state'}).length;
  assert.equal((await pollReproduction({controller:recovered,key,bridge})).reason,pauseReason);
  assert.equal(recovered.store.events({type:'controller_state'}).length,noteCount);
  lookupState = {...lookupState,deduplication_supported:true};
  assert.equal((await pollReproduction({controller:recovered,key,bridge})).status,'running');
  assert.equal(sent.length,2);
  assert.deepEqual(sent[0],sent[1]);
  assert.deepEqual(recovered.status().budget.spent,cost);
  assert.equal(listReproductions(recovered).length,1);
  lookupState = {state:'found',receipt:receipt(recovered.status().operations[key],'running','different-job')};
  const inconsistent = await pollReproduction({controller:recovered,key,bridge});
  assert.equal(inconsistent.job_id,'factory-job-1');
  assert.match(inconsistent.reason,/different job/);
  assert.equal(recovered.store.events({type:'operation_receipt'}).length,1);
});

for (const symptom of [true,false]) test(`a late independent report is retained once (symptom reproduced = ${symptom})`,async t=>{
  const {submitReproduction,pollReproduction,listReproductions} = await import('./reproduction.js');
  const {controller,reopen,peer,candidateRef,session,planRef,proof} = fixture(t);
  const report_sha256 = 'a'.repeat(64);
  const bridge = {submit:async intent=>({...receipt(intent,'completed'),report_sha256})};
  const waiting = await submitReproduction({controller,candidateRef,planRef,session,bridge,
    reportReader:async()=>{throw new Error('observer offline');}});
  assert.equal(waiting.status,'awaiting_report');
  const recovered = reopen();
  assert.equal(listReproductions(recovered)[0].reason,'observer offline');
  assert.equal(listReproductions(recovered)[0].report_sha256,report_sha256);
  const concurrent = peer();
  const reproductionRef = proof(symptom);
  const reportReader = async()=>({reproductionRef});
  const [first,second] = await Promise.all([
    pollReproduction({controller:recovered,key:waiting.key,reportReader}),
    pollReproduction({controller:concurrent,key:waiting.key,reportReader}),
  ]);
  assert.deepEqual(first,second);
  assert.equal(first.status,symptom?'opened':'no_attempt');
  assert.equal(Boolean(first.opportunity_ref),symptom);
  assert.deepEqual(first.reproduction_ref,reproductionRef);
  assert(first.assessment_ref);
  assert.deepEqual(listReproductions(reopen()),[first]);
  assert.deepEqual(reopen().status().budget.spent,cost);
});

test('generic workflow skips producer-owned sessions and still reads finished runs',async t=>{
  const {submitReproduction} = await import('./reproduction.js');
  const {controller,peer,candidateRef,session,planRef} = fixture(t);
  const running = await submitReproduction({controller,candidateRef,planRef,session,
    bridge:{submit:async intent=>receipt(intent,'running')}});
  let readRuns = 0;
  const generic = peer();
  const report = await runLoop({controller:generic,profile:generic.profile,mapRef:session.mapRef,capabilities:{
    readOperation:()=>assert.fail('Generic workflow claimed a producer-owned operation'),
    readRuns:async()=>{readRuns++;return [];},
  }});
  assert.equal(report.error_code,undefined);
  assert.equal(readRuns,1);
  const operation = generic.status().operations[running.key];
  assert.equal(operation.status,'running');
  assert.equal(generic.status().sessions[operation.sessionId].status,'diagnosing');
});

test('stale readiness prevents a submission from creating a session, intent or reservation',async t=>{
  const {submitReproduction} = await import('./reproduction.js');
  const {controller,candidateRef,session,planRef} = fixture(t);
  controller.setReadiness('read_runs','stale',{map_ref:session.mapRef});
  await assert.rejects(submitReproduction({controller,candidateRef,planRef,session,
    bridge:{submit:async()=>assert.fail('A1 capability is stale')}}),{code:'OPERATION_UNVERIFIED'});
  const {operations,sessions,budget} = controller.status();
  assert.deepEqual(operations,{});
  assert.deepEqual(sessions,{});
  assert.equal(budget.spent.spark_time_h,0);
});

test('a report arriving after the grant expires is retained for review without opening',async t=>{
  const {submitReproduction,pollReproduction} = await import('./reproduction.js');
  const {controller,candidateRef,session,planRef,proof} = fixture(t);
  const waiting = await submitReproduction({controller,candidateRef,planRef,session,
    bridge:{submit:async intent=>receipt(intent,'completed')}});
  controller.now = () => Date.parse('2100-01-01T00:00:00Z');
  const reproductionRef = proof(true);
  const result = await pollReproduction({controller,key:waiting.key,reportReader:async()=>({reproductionRef})});
  assert.equal(result.status,'needs_review');
  assert.deepEqual(result.reproduction_ref,reproductionRef);
  assert.equal(result.opportunity_ref,null);
  const {content} = controller.store.resolve(result.assessment_ref).payload;
  assert.equal(content.opening.reproduction.status,'passed');
  assert.equal(content.opening.budget.status,'unavailable');
});
