import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, writeFile, mkdir, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { createHash } from 'node:crypto';
import { spawnSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { loadProfile } from '../profiles/index.js';
import { inspectSources, redact, affectedSessions } from '../inspect/index.js';
import { observe, diagnose, evaluateOpportunity, rankOpportunities, freezeExperiment, runLoop, summarizeTrace } from '../workflow/index.js';
import { improverMetrics, selectImproverCampaign, validatePairedConfirmation } from '../workflow/improver.js';
import { loadSkills, skillContext } from '../skills/index.js';
const profile=loadProfile();
const ref={id:'parent',sha256:'a'.repeat(64)};
const env={id:'env',sha256:'b'.repeat(64)};
const conditions={workload:'p128',protocol:'warm-v1',hardware:'spark-1',model:'model-v1'};
const metric=(value,status='measured')=>({quantity:'quality',unit:'count',boundary:'all',aggregation:'count',direction:'higher',value,status,conditions:{...conditions}});
const runs=()=>['a','b','c'].map((id,i)=>({id,status:'finished',visibility:'development',inputs_approved:true,task_id:i?'two':'one',environment_ref:env,signals:[{target_ref:ref,symptom:'quality drop',metric:metric(0),baseline:metric(1),evidence_refs:[ref]}]}));
const zero={spark_time_h:0,tokens:0,model_calls:0,hidden_loop_queries:0};
const cost={...zero,tokens:20,model_calls:2};
const allowance={id:'human-budget',spark_time_h:10,tokens:100,model_calls:10,concurrent_sessions:1,
  hidden_loop_queries:{per_session:1,lifetime:2},improver_share:.2,autonomy_level_ceiling:'A1',expires_at:'2099-01-01T00:00:00Z'};
const budget=()=>({now:Date.parse('2026-11-17T00:00:00Z'),diagnosisCost:cost,sessionCost:cost,
 state:{level:'A1',budgetRef:ref,sessions:{},lifetimeQueries:0,budget:{...allowance,spent:{...zero},partitions:{factory:{...zero}}}}});
const reproduction=op=>({ref:env,producer:{role:'lab'},visibility:'development',payload:{
 candidate_id:op.id,comparison_key:op.key,parent_ref:op.target_ref,environment_ref:op.environment_ref,
 run_id:'replayed-parent',inputs_ref:ref,inputs_approved:true,symptom_reproduced:true,headroom:.5,parent_mandatory_passed:true
}});
const diagnosisEvidence=(target=ref,diagnosisRef=env)=>({
 alternative_causes:[{cause:'measurement artefact',rejected_by:ref},{cause:'upstream',rejected_by:ref}],success_habits:[ref],
 factory_trace:ref,falsification_checks:['fails'],mechanism:'generalizable mechanism',attribution:'implementation',
 authorized_component:target,new_diagnosis_ref:diagnosisRef
});
test('mixed prompt workloads cannot establish recurrence', () => {
 const mixed = runs();
 for (const [index, run] of mixed.entries()) {
   run.visibility = 'development';
   const signal = run.signals[0];
   const common = { protocol: 'warm-v1', hardware: 'spark-1', model: 'model-v1' };
   signal.metric.conditions = { ...common, workload: ['p128', 'p512', 'p2048'][index] };
   signal.baseline.conditions = { ...common, workload: 'p128' };
 }
 const result = observe(mixed, profile);
 assert.equal(result.opportunities.length, 0);
  assert.equal(result.candidates.length, 0);
 assert.equal(result.unavailable.length, 2);
});
async function fixture(t) {const root=await mkdtemp(path.join(tmpdir(),'rsi-source-'));t.after(()=>rm(root,{recursive:true,force:true}));return root;}

test('bounded source inspection never executes source, excludes secrets, flags conflicting documents and code',async t=>{
 const root=await fixture(t);
 await writeFile(path.join(root,'README.md'),'owner: documented\nentry: docs\nAPI_KEY: top-secret\n');
 await writeFile(path.join(root,'main.js'),'owner: actual\nentry: main\nthrow new Error("MUST NOT EXECUTE")');
 await writeFile(path.join(root,'.env'),'owner: secret-owner');
 await mkdir(path.join(root,'hidden'));await writeFile(path.join(root,'hidden','test.md'),'owner: hidden-owner');
 await writeFile(path.join(root,'keys.md'),'-----BEGIN PRIVATE KEY-----\nowner: PEM_SECRET\n-----END PRIVATE KEY-----');
 const map=await inspectSources({factoryPath:root,profile});
 const json=JSON.stringify(map);
 assert(!json.includes('top-secret'));assert(!json.includes('secret-owner'));assert(!json.includes('hidden-owner'));assert(!json.includes('PEM_SECRET'));
 assert(map.findings.some(f=>f.status==='contradicted'));assert(map.findings.every(f=>f.knowledge_status!=='measured'));
 assert(map.readiness.every(r=>r.status==='unavailable'));assert(map.sources.every(s=>s.sha256.length===64));assert(map.conflicts.length);
});
test('refresh keeps stable findings and marks only changed dependencies stale; sessions retain map pins',async t=>{
 const root=await fixture(t);await writeFile(path.join(root,'a.md'),'owner: Alice');await writeFile(path.join(root,'b.md'),'entry: B');
 const first=await inspectSources({factoryPath:root,profile});await writeFile(path.join(root,'a.md'),'owner: Changed');
 const next=await inspectSources({factoryPath:root,profile,previous:first});
 assert.equal(next.findings.find(f=>f.source.path==='b.md').id,first.findings.find(f=>f.source.path==='b.md').id);
 assert(next.findings.some(f=>f.source.path==='a.md'&&f.status==='stale'));
 const sessions=[{id:'one',mapRef:ref,map_dependencies:[{path:'a.md'}]},{id:'two',mapRef:env,map_dependencies:[{path:'b.md'}]}];
 assert.deepEqual(affectedSessions(first,next,sessions).map(s=>s.session_id),['one']);assert.equal(sessions[0].mapRef,ref);
});
test('inspection deadline and file count produce scoped partial output',async t=>{
 const root=await fixture(t);await writeFile(path.join(root,'a.md'),'owner: A');await writeFile(path.join(root,'b.md'),'owner: B');
 const limited=structuredClone(profile);limited.onboarding.max_files=1;
 const map=await inspectSources({factoryPath:root,profile:limited});assert.equal(map.sources.length,1);assert.equal(map.partial,true);
 let clock=0;const timeout=await inspectSources({factoryPath:root,profile,now:()=>clock+=profile.onboarding.inspection_wall_minutes*60*1000});assert(timeout.partial);assert.equal(timeout.sources.length,0);
});
test('redaction removes complete multiline key blocks',()=>{assert(!redact('-----BEGIN PRIVATE KEY-----\nabc\n-----END PRIVATE KEY-----').includes('abc'));});
test('single run opens no opportunity; real zero and unavailable metric remain distinct',()=>{
 assert.equal(observe(runs().slice(0,1),profile).candidates.length,0);
 const observed=observe(runs(),profile);
 assert.equal(observed.opportunities.length,0);
 assert.equal(observed.candidates[0].status,'candidate');
 assert.equal(observed.candidates[0].metric.value,0);
 const missing=runs();missing[0].signals[0].metric=metric(null,'unavailable');
 const result=observe(missing,profile);assert.equal(result.candidates.length,0);assert.equal(result.unavailable[0].status,'unavailable');
});
test('ranking follows tasks then contract gap then confidence then Spark cost',()=>{
 const base={tasks:['one','two'],runs:['a','b','c']};
 const ranked=rankOpportunities([{...base,id:'cost',contract_gap:2,attribution_confidence:.8,spark_time_estimate:2},{...base,id:'cheap',contract_gap:2,attribution_confidence:.8,spark_time_estimate:1},{...base,id:'tasks',tasks:['1','2','3'],contract_gap:1}],[]);
 assert.deepEqual(ranked.map(o=>o.id),['tasks','cheap','cost']);
});
test('unmapped finished runs expose gaps instead of claiming no scientific recurrence',()=>{
 const unmapped=[{id:'native',status:'finished',visibility:'development',signals:[],unavailable:['Exact reusable target and frozen environment binding missing']}];
 const result=observe(unmapped,profile);
 assert.equal(result.opportunities.length,0);
 assert.deepEqual(result.unavailable,[{run:'native',status:'unavailable',reason:'Exact reusable target and frozen environment binding missing'}]);
 assert.match(result.reason,/Observation mapping incomplete/);
 const implicit=observe([{id:'native',status:'finished',visibility:'development',signals:[]}],profile);
 assert.equal(implicit.unavailable.length,1);assert.match(implicit.reason,/Observation mapping incomplete/);
 assert.equal(observe(runs().slice(0,1),profile).reason,'No recurring comparable symptom meets the configured run and task thresholds');
});
test('all five opening checks require independent reproduction and live human budget for both phases',()=>{
 const op=observe(runs(),profile).candidates[0];
 const proof=reproduction(op), check=(r,b=budget())=>evaluateOpportunity(op,{reproduction:r,budget:b},profile);
 assert.equal(check(proof).status,'open');
 for(const field of ['parent_ref','environment_ref','inputs_ref','run_id','comparison_key','inputs_approved']) {
  const mismatch={...proof,payload:{...proof.payload,[field]:null}};
  assert.equal(check(mismatch).opening.reproduction.status,'unavailable',field);
 }
 assert.equal(check({...proof,payload:{...proof.payload,run_id:'a'}}).status,'candidate');
 assert.equal(check({...proof,producer:{role:'orchestrator'}}).status,'candidate');
 assert.equal(check({...proof,visibility:'restricted'}).status,'candidate');
 const noRepro=check({...proof,payload:{...proof.payload,symptom_reproduced:false}});
 assert.equal(noRepro.decision,'NO_ATTEMPT');assert.equal(noRepro.opening.headroom.value,null);
 for(const [field,value,status] of [['headroom',null,'NEEDS_REVIEW'],['headroom',0,'NO_ATTEMPT'],['parent_mandatory_passed',false,'NO_ATTEMPT']]) {
  assert.equal(check({...proof,payload:{...proof.payload,[field]:value}}).decision,status);
 }
 for(const adjust of [
  b=>{b.now=Date.parse('2100-01-01T00:00:00Z');},
  b=>{b.state.budgetRef=null;},
  b=>{b.state.level='A0';},
  b=>{b.state.budget.autonomy_level_ceiling='A0';},
  b=>{b.state.budget.spent.tokens=70;},
  b=>{b.state.budget.partitions.factory.tokens=50;},
  b=>{b.sessionCost=null;},
  b=>{b.diagnosisCost={...cost,model_calls:null};},
  b=>{b.state.sessions.running={id:'running',status:'prepared'};}
 ]) {
  const b=budget();adjust(b);assert.equal(check(proof,b).opening.budget.status,'unavailable');
 }
});
test('diagnosis consumes independent opening checks, never its own reproduction claims',()=>{
 const op=observe(runs(),profile).candidates[0];
 const evidence=diagnosisEvidence();
 const modelClaims={...evidence,reproduction:reproduction(op).payload};
 assert.equal(diagnose(op,modelClaims,profile).decision,'NEEDS_REVIEW');
 const opened=evaluateOpportunity(op,{reproduction:reproduction(op),budget:budget()},profile);
 assert.equal(diagnose(opened,{},profile).decision,'NEEDS_REVIEW');
 assert.equal(diagnose(opened,modelClaims,profile).decision,'START');
 assert.equal(diagnose(opened,modelClaims,profile).diagnosis.reproduction,undefined);
});
test('only finished development runs under one comparison contribute to recurrence',()=>{
 const original=runs();
 const [candidate]=observe(original,profile).candidates;
 const [reordered]=observe([...original].reverse(),profile).candidates;
 assert.deepEqual(reordered,candidate);
 for(const change of [
  run=>{run.status='running';},
  run=>{run.visibility='custodian_only';},
  run=>{run.inputs_approved=false;},
  run=>{delete run.inputs_approved;},
  run=>{run.environment_ref=ref;},
  run=>{run.signals[0].baseline.direction='lower';},
  run=>{run.signals[0].baseline.value=2;},
  run=>{run.signals[0].parent_execution_ref=env;},
  run=>{run.signals[0].target_kind='verifier';},
  ...['workload','protocol','hardware','model'].map(name=>run=>{
   run.signals[0].metric.conditions[name]='changed';run.signals[0].baseline.conditions[name]='changed';
  })
 ]) {
  const input=runs();change(input[0]);assert.equal(observe(input,profile).candidates.length,0);
 }
 const duplicate=runs();duplicate[1].id=duplicate[0].id;
 assert.equal(observe(duplicate,profile).candidates.length,0);
 const oneTask=runs();oneTask[0].task_id=oneTask[1].task_id;
 assert.equal(observe(oneTask,profile).candidates.length,0);
});
test('improver statistics preserve unavailable costs, deduplicate sessions and enforce evidence thresholds',()=>{
 const metrics=improverMetrics([{session_id:'one',outcome:'qualified',costs:{tokens:null},predictions:{affected_predicted:2,affected_hit:1}}]);
 assert.equal(metrics.prediction_hit_rate.value,.5);assert.equal(metrics.cost_per_confirmed_improvement.tokens.status,'unavailable');
 assert.equal(selectImproverCampaign({ledger:[],opportunities:[],profile,level:'A1',skillRefs:[]}).status,'unavailable');
 assert.throws(()=>validatePairedConfirmation({kind:'paired_sessions',equal_budgets:false}));
});
test('nine skills are pinned and critic/proposer context separation enforced in loader',async()=>{
 const skills=await loadSkills();assert.equal(skills.length,9);assert(skills.every(s=>s.sha256.length===64));
 assert.throws(()=>skillContext({skill:skills.find(s=>s.name==='critic'),role:'critic',recordRefs:[],controller:{buildContext:()=>[]},proposerIdentity:'same',criticIdentity:'same'}));
 assert.throws(()=>skillContext({skill:skills[0],role:'custodian',recordRefs:[],controller:{buildContext:()=>[]}}));
});
test('run stops at unavailable boundary without invoking services or inventing a factory',async()=>{
 let calls=0;const controller={now:()=>Date.now(),status:()=>({level:'A0',budget:{expires_at:'2099-01-01T00:00:00Z'},readiness:{},sessions:{},operations:{}})};
 const result=await runLoop({controller,profile,capabilities:{readRuns:()=>{calls++;return [];}}});
 assert.equal(result.boundary,'read_runs');assert.equal(calls,0);assert.equal(result.cycles.length,0);
});
test('frozen experiments refuse profiler scoring and missing margins',()=>{
 assert.throws(()=>freezeExperiment({}));
 const request={id:'exp',kind:'factory',question:'change?',arms:{A:ref,B:env,differs_in:'one'},held_equal:['budget'],workloads:{confirmation:env},target:{margin:.1},guards:[{limit:0}],protocol:{profiler_attached:true,order:'alternate',warmup_discard:1},budget:{},stop_rules:['stop'],required_returns:[],environment_record:'required',frozen_at:'2026-11-17T00:00:00Z'};
 assert.throws(()=>freezeExperiment(request));
});
import { Store } from '../store/index.js';
import { Controller } from '../core/index.js';
import { createRecord } from '../records/index.js';
import { main } from '../cli/index.js';

test('a resumed diagnostic opens the same logical opportunity only after trusted evidence',async t=>{
 for(const independent of [false,true]) await t.test(independent?'independent Lab proof':'model-authored proof',async t=>{
  const dir=await mkdtemp(path.join(tmpdir(),'rsi-observation-')),store=new Store(dir),factoryId='observation-fixture';
  t.after(async()=>{store.close();await rm(dir,{recursive:true,force:true});});
  const controller=()=>new Controller({store,profile,factoryId});
  const c=controller();
  const put=(kind,payload,role='controller',refs=[])=>store.put(createRecord({kind,factory_id:factoryId,
    payload,producer:{role,skills:[],models:[]},refs}));
  const artifact=(artifact_type,content)=>put('artifact',{artifact_type,content});
  const targetRef=put('target',{object_id:'worker',scope:'factory',mutable_paths:['body'],protected_paths:['judge'],effect_class:'pure'});
  const environmentRef=artifact('environment','pinned environment');
  const mapRef=put('factory_map_snapshot',{sources:[],findings:[],readiness:[],mapping:[],gaps:[]});
  const policyRef=artifact('policy','reviewed policy');
  const adapterRef=artifact('adapter',{version:'reviewed'});
  const profileRef=put('target_profile',{mandatory_tests:['visible'],objective:'quality',margins:{gain:.1},
   guards:{},splits:{},limits:{},actor_identities:{proposer:'proposer',critic:'independent'},headroom_minimum:.2});
  const inputsRef=artifact('visible_inputs','approved reproduction input');
  const diagnosisRef=artifact('retained_diagnosis','exact diagnosis evidence');
  const observed=runs().map(run=>({...run,environment_ref:environmentRef,
   signals:run.signals.map(signal=>({...signal,target_ref:targetRef,profile_ref:profileRef,evidence_refs:[inputsRef]}))}));
  const [candidate]=observe(observed,profile).candidates;
  const proof={...reproduction(candidate).payload,inputs_ref:inputsRef};
  const proofRef=put('artifact',{artifact_type:'rsi_opportunity_reproduction',content:proof},
    independent?'lab':'orchestrator',[targetRef,environmentRef,inputsRef]);
  const skills=await loadSkills();
  const skillRecords=new Map(skills.map(skill=>[skill.name,artifact('rsi_skill',skill)]));
  const pins={targetRef,profileRef,mapRef,policyRef,adapterRef,improverRefs:[...skillRecords.values()]};
  c.setBudget(allowance,{role:'human'});
  for(const operation of ['read_runs','submit_lab_experiment']) c.setReadiness(operation,'verified',{source:'reviewed test capability'});
  c.advanceAutonomy('A1',{mapRef});
  let submitted=0,reconciled=0,interpreted=0,diagnosed=0;
  const skillsByStage={designExperiment:'design-experiment',prepareDiagnosticSession:'design-experiment',
   interpretResults:'interpret-results',diagnose:'diagnose'};
  const receipt=(intent,status)=>({...intent.request,adapter_version:intent.adapter_version,arguments_used:intent.request,
   status,job_id:'diagnostic-job',...(status==='completed'?{visible_export_ref:proofRef}: {})});
  const capabilities={
   readRuns:()=>observed,
   planOpportunityBudget:()=>({diagnosisCost:cost,sessionCost:cost}),
   planModel:({name,input})=>({skillRef:skillRecords.get(skillsByStage[name]),cost:zero,
    contextRefs:[input.opportunityRef,input.requestRef,input.visible_export_ref].filter(Boolean)}),
   diagnose:()=>{diagnosed++;return diagnosisEvidence(targetRef,diagnosisRef);},
   designExperiment:()=>({id:'diagnostic-experiment',kind:'factory',question:'Does the visible symptom reproduce?',
    arms:{A:targetRef,B:targetRef,differs_in:'visibility sample'},held_equal:['parent'],workloads:{confirmation:inputsRef},
    target:{margin:.1},guards:[{limit:0}],protocol:{profiler_attached:false,order:'alternate',warmup_discard:1},
    budget:zero,stop_rules:['bounded'],required_returns:[],environment_record:environmentRef,frozen_at:'2026-11-17T00:00:00Z'}),
   prepareDiagnosticSession:()=>({id:'diagnostic-session',...pins}),
   planOperation:()=>({idempotencyKey:'one-diagnostic-job',inputs:[targetRef],cost:zero,deadline:'2099-01-01T00:00:00Z'}),
   executeOperation:({intent})=>{submitted++;return receipt(intent,'running');},
   readOperation:intent=>{reconciled++;return receipt(intent,'completed');},
   interpretResults:()=>{interpreted++;return {...diagnosisEvidence(targetRef,diagnosisRef),reproduction:proof};}
  };
  const run=(controller,opportunities=[])=>runLoop({controller,profile,capabilities,mapRef,skillRefs:skills,opportunities});
  const first=await run(c);
  assert.equal(first.boundary,'submit_lab_experiment',JSON.stringify(first));
  assert.equal(Object.keys(c.status().opportunityOpenings??{}).length,0);
  const reopened=controller(),decisions=[];
  const resumed=await run(reopened,decisions);
  assert.equal(resumed.error_code,undefined,JSON.stringify(resumed));
  assert.equal(reopened.status().sessions['diagnostic-session'].status,'NO_IMPROVEMENT');
  const opening=reopened.status().opportunityOpenings?.[candidate.id];
  assert.equal(Boolean(opening),independent);
  if(independent) {
   assert(decisions.some(decision=>decision.status==='open'&&decision.decision==='START'));
   const opened=store.resolve(opening.ref);
   assert.equal(opened.payload.opening.headroom.minimum,.2);
   assert(opened.refs.some(ref=>ref.id===inputsRef.id));
   const costs={diagnosisCost:cost,sessionCost:cost};
   assert.deepEqual(reopened.openObservedOpportunity(candidate,proofRef,costs).ref,opening.ref);
   assert.equal(reopened.openObservedOpportunity(candidate,null,costs).ref,null);
  }
  const replay=await run(controller());
  assert.equal(replay.error_code,undefined,JSON.stringify(replay));
  assert.equal(submitted,1);assert.equal(reconciled,1);assert.equal(diagnosed,0);
  assert.equal(interpreted,independent?1:0);
 });
});

test('orchestration resumes recorded prepared session, independently qualifies and admits only sandbox',async t=>{
 const dir=await mkdtemp(path.join(tmpdir(),'rsi-workflow-')),store=new Store(dir);t.after(async()=>{store.close();await rm(dir,{recursive:true,force:true});});
 const p=structuredClone(profile);p.autonomy.a2_needs_sound_diagnoses=1;p.workflow.max_cycles=1;
 const put=(kind,payload,producer='controller',visibility='development')=>store.put(createRecord({kind,factory_id:'recorded',producer:{role:producer,skills:[],models:[]},visibility,payload}));
 const boundary={verifyAttestation:async(q,expected)=>{assert.equal(q.stage,expected.stage);assert.deepEqual(q.child_ref,expected.child_ref);assert.deepEqual(q.evidence_ref,expected.evidence_ref);return q.signature==='handwritten-independent-record';}};
 const c=new Controller({store,profile:p,factoryId:'recorded',boundary});
 c.setBudget({id:'budget-recorded',spark_time_h:10,tokens:1000,model_calls:100,concurrent_sessions:1,hidden_loop_queries:{per_session:10,lifetime:100},improver_share:.2,autonomy_level_ceiling:'A2',expires_at:'2099-01-01T00:00:00Z'},{role:'human'});
 for(const op of ['read_runs','create_child','request_qualification','admit_child'])c.setReadiness(op,'verified',{source:'handwritten operation proof'});
 const mapRef=put('factory_map_snapshot',{sources:[],findings:[],readiness:[],mapping:[],gaps:[]});c.advanceAutonomy('A1',{mapRef});
 const requestRef=put('artifact',{artifact_type:'diagnostic_request',content:'recorded request'});
 const opp=put('opportunity',{symptom:'recorded',runs:['a','b','c'],tasks:['one','two'],trigger:'rsi_selected'});
 const diagnosis=put('evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{},diagnosis_ref:opp,attribution_overturned:false},'lab');c.recordSoundDiagnosis(opp,diagnosis);c.advanceAutonomy('A2');
 const interfaceRef=put('artifact',{artifact_type:'interface',content:'fixed'});
 const targetRef=put('target',{object_id:'object',scope:'factory',interface_ref:interfaceRef,mutable_paths:['body'],may_change:['body'],protected_paths:['judge'],effect_class:'pure'});
 const childRef=put('target',{object_id:'object',scope:'factory',interface_ref:interfaceRef,mutable_paths:['body'],may_change:['body'],protected_paths:['judge'],effect_class:'pure',parent_ref:targetRef,version:'child'});
 const profileRef=put('target_profile',{mandatory_tests:['test'],objective:'quality',actor_identities:{proposer:'proposer',critic:'independent-critic'},scoring_extensions:'disabled',margins:{gain:.1},guards:{quality:1},limits:{attempts:3},splits:{development:'d',loop:'l',final:'f',confirmation:'c'}});
 const policyRef=put('artifact',{artifact_type:'policy',content:'fixed'}),adapterRef=put('artifact',{artifact_type:'adapter',content:{version:'recorded-v1'}});
 const skills=await loadSkills();const refs=new Map(skills.map(s=>[s.name,put('artifact',{artifact_type:'rsi_skill',content:s})]));
 const session={id:'recorded-session',scope:'factory',targetRef,profileRef,mapRef,policyRef,adapterRef,improverRefs:[...refs.values()]};c.startSession(session);
 const evidenceRef=put('evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{completed:3}},'lab');
 const livenessRef=put('evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{completed:1},child_ref:childRef,liveness_passed:true},'lab');
 const q={stage:'component',factory_id:'recorded',session_id:session.id,child_ref:childRef,parent_ref:targetRef,profile_ref:profileRef,evidence_ref:evidenceRef,signature:'handwritten-independent-record',verdict:'QUALIFIED',integrity_passed:true,mandatory_parent_tests_passed:true,guards_passed:true,run_size:'full',profiler_attached:false};
 const zero={spark_time_h:0,tokens:0,model_calls:0,hidden_loop_queries:0};const executed=[];
 const capabilities={
  planModel:({name})=>({contextRefs:[],cost:zero,skillRef:refs.get(name==='reviewChange'?'critic':name==='checkLiveness'?'interpret-results':'make-change')}),
  makeChange:async context=>{assert.equal(context.skill.name,'make-change');assert.equal(context.context.length,0);return {objects:['object'],paths:['body/main.js'],child_ref:childRef,scope:'factory',hypothesis:'reusable change',predictions:{condition:'visible cases'},disproved_if:['no gain'],proposer_id:'proposer'};},
  reviewChange:async()=>({producer:{role:'critic',id:'independent-critic'},deterministic_check:'pass',verdict:'pass'}),
  checkLiveness:async()=>({evidence_ref:livenessRef}),
  planOperation:async({operation,stage})=>({idempotencyKey:`recorded-${operation}-${stage??''}`,inputs:[targetRef],cost:{...zero,hidden_loop_queries:operation==='request_qualification'?1:0},splitHandles:operation==='request_qualification'?[{id:'l',kind:'loop'}]:[],deadline:'2099-01-01T00:00:00Z'}),
  executeOperation:async({intent})=>{executed.push(intent.operation);return {...intent.request,adapter_version:intent.adapter_version,arguments_used:intent.request,status:'completed',job_id:'recorded-job',...(intent.operation==='request_qualification'?{qualification:q,evidence_ref:evidenceRef}:{} )};},
  readRuns:async()=>[]
 };
 const result=await runLoop({controller:c,profile:p,capabilities,skillRefs:skills,mapRef,ledger:()=>store.ledger()});
 assert.equal(result.error_code,undefined,JSON.stringify(result));assert.equal(c.status().sessions[session.id].standing,'rsi_sandbox');assert.deepEqual(executed,['create_child','request_qualification','admit_child']);assert.equal(c.status().sessions[session.id].status,'QUALIFIED');
 const again=await runLoop({controller:new Controller({store,profile:p,factoryId:'recorded',boundary}),profile:p,capabilities,skillRefs:skills,mapRef,ledger:()=>store.ledger()});assert.equal(again.error_code,undefined);assert.equal(executed.length,3);
});

test('CLI budget-first initialization, status, bounded refresh, ledger and honest no-adapter run',async t=>{
 const root=await fixture(t),source=path.join(root,'source'),workspace=path.join(root,'workspace');await mkdir(source);await writeFile(path.join(source,'README.md'),'owner: person\nentry: main');
 const output=[],write=x=>output.push(x);
 await main(['init','--factory',source,'--workspace',workspace],{write});assert.equal(output.at(-1).status,'budget_required');
 const budgetFile=path.join(root,'budget.json');await writeFile(budgetFile,JSON.stringify({id:'cli-budget',spark_time_h:1,tokens:100,model_calls:10,hidden_loop_queries:{per_session:1,lifetime:10},concurrent_sessions:1,improver_share:.2,autonomy_level_ceiling:'A2',expires_at:'2099-01-01T00:00:00Z'}));
 await main(['budget','--workspace',workspace,'--set',budgetFile],{write});assert.equal(output.at(-1).status,'budget_set');
 await main(['init','--factory',source,'--workspace',workspace],{write});assert.equal(output.at(-1).status,'map_published');assert.equal(output.at(-1).map.findings.length,2);
 await main(['status','--workspace',workspace],{write});assert.equal(output.at(-1).level,'A0');
 await main(['refresh','--workspace',workspace],{write});assert.equal(output.at(-1).status,'map_published');
 await main(['run','--workspace',workspace],{write});assert.equal(output.at(-1).boundary,'read_runs');
 const processRun=spawnSync(process.execPath,[fileURLToPath(new URL('../cli/index.js',import.meta.url)),'run','--workspace',workspace],{encoding:'utf8'});assert.equal(processRun.status,0,processRun.stderr);assert.equal(JSON.parse(processRun.stdout).boundary,'read_runs');
 await main(['ledger','--workspace',workspace],{write});assert.deepEqual(output.at(-1),[]);
});

test('CLI retains the workspace skill baseline across process restarts', async t => {
  const root = await fixture(t);
  const source = path.join(root, 'factory');
  await mkdir(source);
  for (const release of ['1', '2', '3', '4']) {
    const workspace = path.join(root, 'workspace-' + release);
    if (release !== '4') {
      const store = new Store(workspace);
      try {
        store.appendEvent('workspace_config', {factoryId: 'old-workspace', factoryPath: source, profile,
          ...(release === '1' ? {} : {skillRelease: release})});
      } finally {
        store.close();
      }
    } else {
      await main(['init', '--factory', source, '--workspace', workspace], {write() {}});
    }
    for (let run = 0; run < 2; run++) {
      await main(['run', '--workspace', workspace], {write() {}});
    }
    const store = new Store(workspace);
    try {
      const actual = store.events({type: 'skill_pinned'}).map(({payload}) => payload.sha256).sort();
      const expected = (await loadSkills({version: release})).map(skill => skill.sha256).sort();
      assert.deepEqual(actual, expected);
    } finally {
      store.close();
    }
  }
});

test('CLI repeated init accepts the same explicit profile after reopening and rejects changed calibration',async t=>{
 const root=await fixture(t),source=path.join(root,'source'),workspace=path.join(root,'workspace'),profileFile=path.join(root,'profile.json');
 await mkdir(source);await writeFile(path.join(source,'README.md'),'owner: person');
 await writeFile(profileFile,JSON.stringify(profile));
 const args=['init','--factory',source,'--workspace',workspace,'--profile',profileFile],output=[],write=x=>output.push(x);
 await main(args,{write});assert.equal(output.at(-1).status,'budget_required');
 // main closes/reopens its store on each call; persisted canonical key order
 // must not turn the same profile into a different configuration.
 await main(args,{write});assert.equal(output.at(-1).status,'budget_required');
 const processInit=spawnSync(process.execPath,[fileURLToPath(new URL('../cli/index.js',import.meta.url)),...args],{encoding:'utf8'});
 assert.equal(processInit.status,0,processInit.stderr);assert.equal(JSON.parse(processInit.stdout).status,'budget_required');
 const changed=structuredClone(profile);changed.onboarding.max_files+=1;await writeFile(profileFile,JSON.stringify(changed));
 await assert.rejects(main(args,{write}),/Workspace already pins another profile/);
 await writeFile(profileFile,JSON.stringify(profile));await main(args,{write});assert.equal(output.at(-1).status,'budget_required');
});

test('trace extracts use exact bounded source quotes and reject forged or hidden evidence',()=>{
 const text='invoked reusable action\ncompleted without error',sha256=createHash('sha256').update(text).digest('hex');
 const summary=summarizeTrace({id:'trace',sha256,text,visibility:'development'},profile);assert.equal(summary.attribution,null);assert.equal(summary.claims[0].source.quote,'invoked reusable action');assert.equal(summary.claims[0].source.line,1);
 assert.throws(()=>summarizeTrace({id:'trace',sha256:'a'.repeat(64),text,visibility:'development'},profile));assert.throws(()=>summarizeTrace({id:'trace',sha256,text,visibility:'custodian_only'},profile));
 const limited=structuredClone(profile);limited.trace_summary.max_chars=5;assert.equal(summarizeTrace({id:'trace',sha256,text,visibility:'development'},limited).claims.length,0);
});
