import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Controller } from '../core/index.js';
import { Store } from '../store/index.js';
import { grantAllowance } from '../../operations/set_allowance.mjs';
import { amendStudyAllowance } from '../../operations/study-allowance.mjs';
import { providerJournal, reconcileProviderReceipts, retireQualificationAllowance } from '../../operations/provider-journal.mjs';
import { control, tick } from '../../operations/orchestrator.mjs';
import { createRecord, digest } from '../records/index.js';

const zero={spark_time_h:0,tokens:0,model_calls:0,hidden_loop_queries:0};
const usage={input_tokens:60,cached_input_tokens:20,output_tokens:50};
function setup(t, changes={}) {
 const dir=mkdtempSync(join(tmpdir(),'rsi-model-accounting-'));let store=new Store(dir),time=Date.parse('2026-11-17T12:00:00Z');
 t.after(()=>{try{store.close();}catch{}rmSync(dir,{recursive:true,force:true});});
 const profile={},create=()=>new Controller({store,profile,factoryId:'factory',now:()=>time});let c=create();
 const budget={id:'budget/one',expires_at:'2026-11-17T13:00:00Z',spark_time_h:1,tokens:100,model_calls:3,hidden_loop_queries:{per_session:0,lifetime:0},concurrent_sessions:1,improver_share:0,autonomy_level_ceiling:'A1',model_budget_mode:'post_call_usage',model_calls_unit:'codex_cli_invocations',post_call:{max_invocation_seconds:60,max_context_bytes:10000,max_output_bytes:4096},...changes};
 c.setBudget(budget,{role:'human'});
 const contextRef=store.put(createRecord({id:'context',kind:'artifact',factory_id:'factory',payload:{artifact_type:'input',content:'Visible source-backed facts'}}));
 const request=(key='one')=>({key,model:'test-model',contextRefs:[contextRef],deadline:new Date(time+60000).toISOString(),limits:{timeout_ms:60000,max_output_bytes:4096}});
 return {get c(){return c;},get store(){return store;},budget,request,advance:ms=>{time+=ms;},reopen:()=>{store.close();store=new Store(dir);c=create();return c;},other:()=>create()};
}
const fails=(fn,code)=>assert.throws(fn,error=>error.code===code);

test('model intent survives real store restart and duplicate keys never reserve another invocation',t=>{
 const x=setup(t);const intent=x.c.beginModelInvocation(x.request());assert.equal(intent.status,'intent');assert.equal(intent.budgetId,'budget/one');assert.equal(intent.context_sha256.length,64);
 assert.equal(x.c.status().budget.spent.model_calls,1);assert.equal(x.c.status().budget.spent.tokens,0);
 x.reopen();fails(()=>x.c.beginModelInvocation(x.request()),'MODEL_REPLAY_REQUIRED');
 fails(()=>x.c.beginModelInvocation(x.request('two')),'MODEL_OUTCOME_UNKNOWN');assert.equal(x.c.status().budget.spent.model_calls,1);
});

test('unknown or invalid usage blocks all fresh reservations and budget replacement until exact receipt recovery',t=>{
 const x=setup(t);x.c.beginModelInvocation(x.request());x.c.markModelInvocationUnknown('one',{reason:'Process exited without durable usage'});x.reopen();
 fails(()=>x.c.charge({cost:zero}),'MODEL_OUTCOME_UNKNOWN');
 fails(()=>x.c.setBudget({...x.budget,id:'budget/two'},{role:'human'}),'BUDGET_REPLACEMENT_BLOCKED');
 for(const invalid of [null,{input_tokens:null,cached_input_tokens:0,output_tokens:1},{input_tokens:1,cached_input_tokens:2,output_tokens:1},{input_tokens:1,cached_input_tokens:0,output_tokens:-1},{input_tokens:1.1,cached_input_tokens:0,output_tokens:1},{input_tokens:Number.MAX_SAFE_INTEGER,cached_input_tokens:0,output_tokens:1}])fails(()=>x.c.completeModelInvocation('one',{usage:invalid,outcome:'invalid'}),'INVALID_MODEL_USAGE');
 assert.equal(x.c.status().budget.spent.tokens,0);assert.equal(x.c.status().modelInvocations.one.status,'outcome_unknown');
 x.c.completeModelInvocation('one',{usage:{input_tokens:5,cached_input_tokens:1,output_tokens:2},outcome:'invalid'});
 assert.equal(x.c.status().budget.spent.tokens,7);x.c.beginModelInvocation(x.request('two'));
});

test('completed usage may exceed final-call threshold and expiry; duplicate exact receipt never double charges',t=>{
 const x=setup(t);x.c.beginModelInvocation(x.request());x.advance(7200000);
 const receipt={usage,outcome:'completed'};const completed=x.c.completeModelInvocation('one',receipt);
 assert.equal(completed.token_overrun,10);assert.equal(x.c.status().budget.spent.tokens,110);
 x.reopen();x.c.completeModelInvocation('one',receipt);assert.equal(x.c.status().budget.spent.tokens,110);
 fails(()=>x.c.completeModelInvocation('one',{...receipt,outcome:'invalid'}),'MODEL_RECEIPT_CONFLICT');
 fails(()=>x.c.markModelInvocationUnknown('one',{reason:'late timeout'}),'MODEL_RECEIPT_CONFLICT');
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXPIRED');
 const successor={...x.budget,id:'budget/two',expires_at:'2026-11-18T13:00:00Z'};x.c.setBudget(successor,{role:'human'});
 x.c.completeModelInvocation('one',receipt);assert.equal(x.c.status().budget.spent.tokens,0);assert.equal(x.c.status().budgetHistory['budget/one'].spent.tokens,110);
});

test('token stop threshold and invocation partition limits apply before launching again',t=>{
 const x=setup(t,{tokens:10,model_calls:1});x.c.beginModelInvocation(x.request());x.c.completeModelInvocation('one',{usage:{input_tokens:8,cached_input_tokens:0,output_tokens:2},outcome:'completed'});
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXHAUSTED');assert.equal(x.c.status().budget.spent.model_calls,1);
});

test('invocation count stops fresh calls even when tokens remain',t=>{
 const x=setup(t,{tokens:10000,model_calls:1});x.c.beginModelInvocation(x.request());
 x.c.completeModelInvocation('one',{usage:{input_tokens:1,cached_input_tokens:0,output_tokens:1},outcome:'completed'});
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXHAUSTED');assert.equal(x.c.status().budget.spent.model_calls,1);assert.equal(x.c.status().budget.spent.tokens,2);
});

test('final-call partition overrun is retained and blocks only the exhausted budget partition',t=>{
 const x=setup(t,{improver_share:.5,model_calls:10,tokens:100});x.c.beginModelInvocation(x.request());
 const receipt=x.c.completeModelInvocation('one',{usage:{input_tokens:40,cached_input_tokens:5,output_tokens:20},outcome:'completed'});
 assert.equal(receipt.token_overrun,0);assert.equal(receipt.partition_token_overrun,10);
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXHAUSTED');
 x.c.beginModelInvocation({...x.request('improver'),scope:'improver'});assert.equal(x.c.status().budget.spent.model_calls,2);
});

test('stale controllers cannot race a second committed invocation',t=>{
 const x=setup(t),other=x.other();x.c.beginModelInvocation(x.request());fails(()=>other.beginModelInvocation(x.request('two')),'STALE_CONTROLLER');x.reopen();assert.equal(Object.keys(x.c.status().modelInvocations).length,1);assert.equal(x.c.status().budget.spent.model_calls,1);
});

test('post-call mode is explicit and rejects limits, expired deadlines and oversized contexts',t=>{
 const x=setup(t);
 fails(()=>x.c.setBudget({...x.budget,id:'bad',post_call:{...x.budget.post_call,max_context_bytes:0}},{role:'human'}),'INVALID_BUDGET');
 fails(()=>x.c.beginModelInvocation({...x.request(),limits:{timeout_ms:60001,max_output_bytes:4096}}),'MODEL_INVOCATION_LIMIT');
 fails(()=>x.c.beginModelInvocation({...x.request(),limits:{timeout_ms:60000,max_output_bytes:4097}}),'MODEL_INVOCATION_LIMIT');
 fails(()=>x.c.beginModelInvocation({...x.request(),deadline:'2026-11-17T12:02:00Z'}),'DEADLINE_EXCEEDED');
 fails(()=>x.c.beginModelInvocation({...x.request(),contextRefs:[{id:'context',sha256:'a'.repeat(64)}]}),'FORGED_REFERENCE');
 x.c.setBudget({...x.budget,id:'small',post_call:{...x.budget.post_call,max_context_bytes:1}},{role:'human'});
 fails(()=>x.c.beginModelInvocation(x.request()),'MODEL_CONTEXT_LIMIT');
 const ordinary={...x.budget,id:'ordinary'};delete ordinary.model_budget_mode;delete ordinary.model_calls_unit;delete ordinary.post_call;x.c.setBudget(ordinary,{role:'human'});
 fails(()=>x.c.beginModelInvocation(x.request()),'MODEL_BUDGET_MODE_REQUIRED');x.c.charge({cost:{...zero,tokens:10,model_calls:1}});assert.equal(x.c.status().budget.spent.tokens,10);
});

test('human retirement preserves one exact unknown and grants only the sealed successor study',async t=>{
 const x=setup(t,{budget_unit:'codex_tokens',spark_time_h:0,tokens:200000,model_calls:0,model_calls_unit:'agent_invocations'});
 const old={factory_id:'factory',case_id:'a'.repeat(64),enrollment:'b'.repeat(64),source_ref:x.request().contextRefs[0]};
 const key='diagnosis/'+'c'.repeat(64),wire='d'.repeat(32);
 const study={id:'fixture-successor-study',case_id:old.case_id,enrollment_sha256:'e'.repeat(64)};
 const input={factory_id:'factory',case_id:old.case_id,enrollment_sha256:old.enrollment,key,wire_id:wire,budget_id:x.budget.id,
   decision:'retire_qualification_allowance_with_unknown_usage',decision_ref:'Human authorized this exact lost receipt and study.',
   study:{...study,tokens:1000000}};
 x.store.appendEvent('engine_qualification_started',old);
 x.store.appendEvent('engine_improvement_requested',{factory_id:old.factory_id,case_id:old.case_id,key:key.slice(10),source_ref:old.source_ref});
 x.c.beginModelInvocation({...x.request(key),tokenEstimate:50000});
 providerJournal(x.c,key,old.case_id,'diagnosis').onProviderIntent(1,wire);
 x.c.markModelInvocationUnknown(key,{reason:'Original native receipt unavailable'});
 fails(()=>x.c.retireQualificationAllowance(input,{role:'agent'}),'BUDGET_WRITE_FORBIDDEN');
 fails(()=>retireQualificationAllowance(x.c,input),'INVALID_RETIREMENT');
 x.advance(60001);
 fails(()=>retireQualificationAllowance(x.c,{...input,wire_id:'f'.repeat(32)}),'INVALID_RETIREMENT');
 fails(()=>retireQualificationAllowance(x.c,{...input,factory_id:'different'}),'INVALID_RETIREMENT');
 const closed=retireQualificationAllowance(x.c,input);
 assert.deepEqual(closed.usage_gap,{key,wire_id:wire,model:'test-model',state:'outcome_unknown',
   actual_usage:null,confirmed_provider_invocations:0,unconfirmed_provider_invocations:1});
 assert.equal(closed.retirement.retired_allowance_tokens,200000);
 assert.equal(closed.retirement.retired_unspent_limit_tokens,200000);
 assert.equal(x.c.status().budget.spent.tokens,0);
 assert.equal(x.c.status().modelInvocations[key].completion,undefined);
 assert.equal(x.store.events({type:'model_invocation_receipt'}).length,0);
 x.reopen();
 assert.deepEqual(retireQualificationAllowance(x.c,input),closed);
 assert.equal(x.store.events({type:'qualification_allowance_retired'}).length,1);
 assert.equal(x.c.allowsStudyScope(study),true);
 assert.equal(x.c.allowsStudyScope({...study,enrollment_sha256:old.enrollment}),false);
 assert.equal(x.c.hasBlockingModelInvocation(),false);
 const unrelated={reconcileImprovements(){throw Error('Unscoped tick touched the report handoff');}};
 assert.match((await tick(x.c,'3',{handoff:unrelated})).state,/exact enrolled study/);
 assert.match((await tick(x.c,'3',{studyScope:study,handoff:unrelated})).state,/fresh authorized study allowance/);
 fails(()=>x.c.beginModelInvocation({...x.request('new'),tokenEstimate:1000}),'BUDGET_EXPIRED');
 fails(()=>x.c.completeModelInvocation(key,{usage,outcome:'invalid'}),'INVALID_MODEL_USAGE');
 fails(()=>grantAllowance(x.c,{tokens:999999,days:1,expected:x.budget.id}),'INVALID_BUDGET');
 fails(()=>grantAllowance(x.c,{tokens:1000000,days:7,expected:x.budget.id}),'INVALID_BUDGET');
 const previousMode=process.env.RSI_DIAGNOSIS_RUNTIME;
 process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';
 t.after(()=>{if(previousMode===undefined) delete process.env.RSI_DIAGNOSIS_RUNTIME; else process.env.RSI_DIAGNOSIS_RUNTIME=previousMode;});
 control(x.c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:1000000,days:1,expected:x.budget.id});
 const successor=x.c.status().budget;
 assert.notEqual(successor.id,x.budget.id);
 assert.deepEqual(successor.study_scope,study);
 assert.equal(Date.parse(successor.expires_at)-Date.parse(successor.starts_at),86400000);
 assert.deepEqual(x.c.status().budgetHistory[x.budget.id].spent,{...zero,model_calls:1});
 assert.equal(x.c.status().budgetHistory[x.budget.id].expires_at,x.budget.expires_at);
 x.reopen();
 assert.deepEqual(x.c.status().budget.study_scope,study);
 assert.deepEqual(retireQualificationAllowance(x.c,input),closed);
 assert.match((await tick(x.c,'3',{studyScope:{...study,enrollment_sha256:old.enrollment}})).state,/exact enrolled study/);
 await assert.rejects(()=>tick(x.c,'3',{studyScope:study,refresh:async()=>{throw Error('Reached study warmup');},
   model:async()=>{throw Error('Unexpected model dispatch');}}),/Reached study warmup/);
 const late={model:'test-model',wire_id:wire,native_event_sha256:'f'.repeat(64),event:{type:'turn.completed',usage}};
 assert.deepEqual(reconcileProviderReceipts(x.c,{key,timings:[late]}),{state:'invalid',pending:[]});
 assert.deepEqual(reconcileProviderReceipts(x.c,{key,timings:[late]}),{state:'invalid',pending:[]});
 assert.equal(x.c.status().budget.spent.tokens,0);
 assert.equal(x.c.status().budgetHistory[x.budget.id].spent.tokens,110);
 assert.deepEqual(x.c.status().modelInvocations[key].completion.usage,usage);
 assert.equal(x.c.status().qualificationRetirement.actual_usage_at_retirement,null);
 assert.equal(x.c.allowsStudyScope({...study,enrollment_sha256:old.enrollment}),false);
 fails(()=>x.c.beginModelInvocation({...x.request('unscoped'),tokenEstimate:1000}),'MODEL_STUDY_SCOPE_REQUIRED');
 fails(()=>x.c.beginModelInvocation({...x.request('wrong-study'),tokenEstimate:1000,
   studyScope:{...study,enrollment_sha256:old.enrollment}}),'MODEL_STUDY_SCOPE_REQUIRED');
 const put=(id,artifact_type,content,refs=[])=>x.store.put(createRecord({id,kind:'artifact',factory_id:'factory',refs,
   payload:{artifact_type,content}}));
 const evidence=put('transfer-evidence','rsi_engine_observation',{qualification:{enrollment:study.enrollment_sha256}});
 const proposal=put('transfer-request','rsi_capability_requested',{evidence_ref:evidence},[evidence]);
 const revision='9'.repeat(64);
 const qualified={case_id:study.case_id,action:'prediction_cc',result:{status:'qualified_for_isolated_trial',
   candidate:{case_id:study.case_id,revision}}};
 const qualification_ref=put('transfer-qualified','rsi_capability_result',qualified,[proposal]);
 x.store.appendEvent('rsi_capability_result',{...qualified,factory_id:'factory',ref:qualification_ref});
 x.c.beginModelInvocation({...x.request('settled-turn'),tokenEstimate:1000,studyScope:study});
 x.c.completeModelInvocation('settled-turn',{usage,outcome:'invalid'});
 const prior=x.c.status().budget;
 const next={...study,enrollment_sha256:'a'.repeat(64)};
 const change={budget_id:prior.id,expires_at:prior.expires_at,previous:study,successor:next,phase:'search',
   qualification_ref,candidate_revision:revision,decision:'transfer_qualification_study_scope',decision_ref:'Exact human decision',
   approval_subject:'1'.repeat(64),approval_id:'test-approval',operator_id:'operator',
   followthrough:{control_job_id:'7'.repeat(64),order:['control','candidate','candidate','control'],
     selection_rule:'best_passing_same_pack_q4_under_approved_policy'}};
 fails(()=>x.c.transferQualificationStudyScope(change,{role:'agent'}),'BUDGET_WRITE_FORBIDDEN');
 fails(()=>x.c.transferQualificationStudyScope({...change,expires_at:prior.starts_at},{role:'human'}),'INVALID_STUDY_TRANSFER');
 fails(()=>x.c.transferQualificationStudyScope({...change,candidate_revision:'8'.repeat(64)},{role:'human'}),'INVALID_STUDY_TRANSFER');
 const transfer=x.c.transferQualificationStudyScope(change,{role:'human'});
 x.reopen();
 assert.deepEqual(x.c.transferQualificationStudyScope(change,{role:'human'}),transfer);
 assert.equal(x.c.allowsStudyScope(study),false);
 assert.equal(x.c.allowsStudyScope(next),true);
 assert.deepEqual(x.c.status().budget,{...prior,study_scope:next});
 fails(()=>x.c.beginModelInvocation({...x.request('old-scope'),tokenEstimate:1000,studyScope:study}),'MODEL_STUDY_SCOPE_REQUIRED');
 const amendment={factory_id:'factory',budget_id:prior.id,expires_at:prior.expires_at,scope:next,
   previous_tokens:prior.tokens,new_tokens:prior.tokens+222222,operator_id:'operator',
   decision:'amend_qualification_study_token_ceiling',decision_ref:'Exact human ceiling amendment'};
 const amend=(input=amendment)=>amendStudyAllowance(x.c,input);
 const spoof=x.other();
 fails(()=>spoof.amendQualificationStudyAllowance(amendment,{role:'agent'}),'BUDGET_WRITE_FORBIDDEN');
 fails(()=>amend({...amendment,scope:study}),'INVALID_STUDY_ALLOWANCE_AMENDMENT');
 fails(()=>amend({...amendment,expires_at:prior.starts_at}),'INVALID_STUDY_ALLOWANCE_AMENDMENT');
 fails(()=>amend({...amendment,budget_id:x.budget.id}),'INVALID_STUDY_ALLOWANCE_AMENDMENT');
 fails(()=>amend({...amendment,max_lab_jobs:17}),'INVALID_STUDY_ALLOWANCE_AMENDMENT');
 fails(()=>amend({...amendment,previous_tokens:prior.tokens-1}),'STALE_STUDY_ALLOWANCE_AMENDMENT');
 assert.equal(x.store.events({type:'qualification_study_allowance_amended'}).length,0);
 x.c.beginModelInvocation({...x.request('same-study-pending'),tokenEstimate:1000,studyScope:next});
 x.c.markModelInvocationUnknown('same-study-pending',{reason:'Native receipt pending'});
 const before=x.c.status();
 const competing=x.other();
 const receipt=amend();
 assert.equal(receipt.tokens_spent,prior.spent.tokens);
 assert.equal(receipt.calls_reserved,before.budget.spent.model_calls);
 const proof=x.store.resolve(receipt.ref);
 assert.equal(proof.producer.role,'human');
 assert.deepEqual(proof.refs,[before.budgetRef]);
 assert.deepEqual(proof.payload.content.authorization,amendment);
 fails(()=>competing.amendQualificationStudyAllowance({...amendment,decision_ref:'Different racing decision'},{role:'human'}),
   'STALE_CONTROLLER');
 assert.deepEqual(x.c.status().budget,{...before.budget,tokens:amendment.new_tokens});
 assert.deepEqual(x.c.status().budgetRef,before.budgetRef);
 assert.deepEqual(x.c.status().qualificationRetirement,before.qualificationRetirement);
 assert.deepEqual(x.c.status().budgetHistory,before.budgetHistory);
 assert.deepEqual(x.c.status().modelInvocations,before.modelInvocations);
 assert.equal(x.c.hasBlockingModelInvocation(),true);
 fails(()=>x.c.beginModelInvocation({...x.request('must-stay-blocked'),tokenEstimate:1000,studyScope:next}),'MODEL_OUTCOME_UNKNOWN');
 x.reopen();
 assert.deepEqual(amend(),receipt);
 fails(()=>amend({...amendment,new_tokens:amendment.new_tokens+1}),'STUDY_ALLOWANCE_DECISION_CONFLICT');
 assert.equal(x.store.events({type:'qualification_study_allowance_amended'}).length,1);
 x.c.completeModelInvocation('same-study-pending',{usage,outcome:'invalid'});
 assert.equal(x.c.status().budget.spent.tokens,before.budget.spent.tokens+110);
 assert.equal(x.c.status().budget.spent.model_calls,before.budget.spent.model_calls);
 const amended=x.c.status().budget;
 const confirmation={...study,enrollment_sha256:'2'.repeat(64)};
 const follow={...change,phase:'confirmation',previous:next,successor:confirmation};
 fails(()=>x.c.transferQualificationStudyScope({...follow,approval_id:'invented'},{role:'human'}),'INVALID_STUDY_TRANSFER');
 x.c.transferQualificationStudyScope(follow,{role:'human'});
 assert.deepEqual(x.c.status().budget,{...amended,study_scope:confirmation});
 assert.equal(x.c.allowsStudyScope(next),false);
 assert.equal(x.c.allowsStudyScope(confirmation),true);
 const newIntent=x.c.beginModelInvocation({...x.request('new-study-turn'),tokenEstimate:prior.tokens,studyScope:confirmation});
 assert.deepEqual(newIntent.allowance_amendment_ref,receipt.ref);
 x.c.markModelInvocationUnknown('new-study-turn',{reason:'A separate failed future turn'});
 assert.equal(x.c.hasBlockingModelInvocation(),true);
 fails(()=>x.c.beginModelInvocation({...x.request('next'),tokenEstimate:1000}),'MODEL_OUTCOME_UNKNOWN');
 fails(()=>retireQualificationAllowance(x.c,{...input,decision_ref:'another attempted retirement'}),'RETIREMENT_ALREADY_USED');
});


test('same-pack confirmation and consecutive optimization approvals preserve the exact study history and allowance',t=>{
 const x=setup(t,{budget_unit:'codex_tokens',spark_time_h:0,tokens:200000,model_calls:0,model_calls_unit:'agent_invocations'});
 const factory_id='factory',case_id=digest('amendment case'),enrollment=digest('old qualification');
 const source_ref=x.request().contextRefs[0], originalKey=digest('unreceipted invocation');
 const key='diagnosis/'+originalKey,wire_id=digest('unreceipted provider wire').slice(0,32);
 const previous={id:'confirmation-fixture',case_id,enrollment_sha256:digest('initial study')};
 x.store.appendEvent('engine_qualification_started',{factory_id,case_id,enrollment,source_ref});
 x.store.appendEvent('engine_improvement_requested',{factory_id,case_id,key:originalKey,source_ref});
 x.c.beginModelInvocation({...x.request(key),tokenEstimate:1000});
 providerJournal(x.c,key,case_id,'diagnosis').onProviderIntent(1,wire_id);
 x.c.markModelInvocationUnknown(key,{reason:'Original native receipt unavailable'});
 x.advance(60001);
 retireQualificationAllowance(x.c,{factory_id,case_id,enrollment_sha256:enrollment,key,wire_id,budget_id:x.budget.id,
   decision:'retire_qualification_allowance_with_unknown_usage',decision_ref:'Close the old allowance.',
   study:{...previous,tokens:1000000}});
 grantAllowance(x.c,{tokens:1000000,days:1,expected:x.budget.id},{startDiagnosis:true});
 const before=x.c.status().budget;
 const search={...previous,enrollment_sha256:digest('approved search')};
 const successor={...search,enrollment_sha256:digest('sealed matched Q2')};
 const record=(type,content,refs=[])=>x.store.put(createRecord({kind:'artifact',factory_id,refs,
   payload:{artifact_type:type,content}}));
 const input=record('rsi_engine_observation',{qualification:{enrollment:previous.enrollment_sha256}});
 const request=record('rsi_capability_requested',{evidence_ref:input},[input]);
 const candidate_revision=digest('qualified predictor');
 const qualified={case_id,action:'prediction_cc',result:{status:'qualified_for_isolated_trial',
   candidate:{case_id,revision:candidate_revision}}};
 const qualification_ref=record('rsi_capability_result',qualified,[request]);
 x.store.appendEvent('rsi_capability_result',{...qualified,factory_id,ref:qualification_ref});
 const order=['control','candidate','candidate','control'];
 const oldApproval={budget_id:before.id,expires_at:before.expires_at,previous,successor:search,phase:'search',
   qualification_ref,candidate_revision,decision:'transfer_qualification_study_scope',decision_ref:'Approve the original Q4 follow-through.',
   approval_subject:digest('original approval'),approval_id:'original-q4',operator_id:'operator',
   followthrough:{control_job_id:digest('Q4 fixed control'),order,
     selection_rule:'best_passing_same_pack_q4_under_approved_policy'}};
 const oldReceipt=x.c.transferQualificationStudyScope(oldApproval,{role:'human'});
 const scope={factory_id,case_id,study_id:search.id,enrollment:search.enrollment_sha256,performance_phase:'search'};
 x.store.appendEvent('engine_qualification_started',{...scope,
   performance_study:{default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4}});
 const amendment={selection_rule:'best_default_vs_generated_same_pack',model_sha256:digest('actual Q2 pack'),order,
   approval_id:'fresh-q2',operator_id:'operator',decision_ref:'Approve the exact four matched Q2 jobs.'};
 const {followthrough,...old}=oldApproval;
 const changed={...old,previous:search,successor,phase:'confirmation',approval_subject:successor.enrollment_sha256,
   approval_id:amendment.approval_id,decision_ref:amendment.decision_ref,confirmation_amendment:amendment};
 const transfer=value=>x.c.transferQualificationStudyScope(value,{role:'human'});
 fails(()=>x.c.transferQualificationStudyScope(changed,{role:'agent'}),'BUDGET_WRITE_FORBIDDEN');
 fails(()=>transfer(changed),'INVALID_STUDY_TRANSFER');
 for (let number=1;number<=12;number++) {
   const job_id=digest('settled search job '+number);
   x.store.appendEvent('engine_qualification_reserved',{...scope,number,job:{job_id}});
   if (number!==12) x.store.appendEvent('engine_qualification_released',{...scope,number,job_id,
     uc6:{result:'passed',junit_sha256:digest('UC6 '+number)}});
 }
 fails(()=>transfer(changed),'PENDING_STUDY_RESERVATION');
 x.store.appendEvent('engine_qualification_released',{...scope,number:12,job_id:digest('settled search job 12'),
   uc6:{result:'passed',junit_sha256:digest('UC6 12')}});
 fails(()=>transfer({...changed,followthrough}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...changed,expires_at:before.starts_at}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...changed,approval_subject:oldApproval.approval_subject}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...changed,approval_id:oldApproval.approval_id,
   confirmation_amendment:{...amendment,approval_id:oldApproval.approval_id}}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...changed,operator_id:'another operator'}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...changed,decision_ref:'Unrelated approval reference'}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...changed,confirmation_amendment:{...amendment,order:['control','control','candidate','candidate']}}),
   'INVALID_STUDY_TRANSFER');
 const accepted=transfer(changed);
 assert.deepEqual(accepted.confirmation_amendment,amendment);
 assert.equal(accepted.followthrough,undefined);
 assert.deepEqual(x.c.status().budget,{...before,study_scope:successor});
 x.reopen();
 assert.deepEqual(transfer(changed),accepted);
 assert.deepEqual(x.store.events({type:'qualification_study_scope_transferred'}).map(row=>row.payload),[oldReceipt,accepted]);
 fails(()=>transfer({...changed,confirmation_amendment:{...amendment,model_sha256:digest('other pack')}}),'STALE_STUDY_TRANSFER');

 const optimizationScope={...successor,enrollment_sha256:digest('approved Q2 optimization')};
 const authority={model_sha256:amendment.model_sha256,max_jobs:4,approval_id:'fresh-optimization',operator_id:'operator',
   decision_ref:'Approve one Q2 optimization round.',source_confirmation_enrollment_sha256:successor.enrollment_sha256};
 const {confirmation_amendment,...matched}=changed;
 const optimize={...matched,previous:successor,successor:optimizationScope,phase:'optimization',
   approval_subject:optimizationScope.enrollment_sha256,approval_id:authority.approval_id,decision_ref:authority.decision_ref,
   performance_optimization:authority,matrix_approval_subject:digest('native campaign approval')};
 fails(()=>transfer(optimize),'INVALID_STUDY_TRANSFER');
 const confirmationScope={...scope,enrollment:successor.enrollment_sha256,performance_phase:'confirmation'};
 x.store.appendEvent('engine_qualification_started',{...confirmationScope,
   performance_study:{default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4}});
 for (let number=1;number<=4;number++) {
   const job_id=digest('confirmed job '+number);
   const job={job_id,subject:{model_sha256:authority.model_sha256}};
   x.store.appendEvent('engine_qualification_reserved',{...confirmationScope,number,job});
   if (number!==4) x.store.appendEvent('engine_qualification_released',{...confirmationScope,number,job_id,
     uc6:{result:'passed',junit_sha256:digest('confirmation UC6 '+number)}});
 }
 fails(()=>transfer(optimize),'INVALID_STUDY_TRANSFER');
 x.store.appendEvent('engine_qualification_released',{...confirmationScope,number:4,job_id:digest('confirmed job 4'),
   uc6:{result:'passed',junit_sha256:digest('confirmation UC6 4')}});
 fails(()=>transfer({...optimize,performance_optimization:{...authority,max_jobs:5}}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...optimize,performance_optimization:{...authority,model_sha256:digest('another pack')}}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...optimize,approval_subject:amendment.model_sha256}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...optimize,matrix_approval_subject:undefined}),'INVALID_STUDY_TRANSFER');
 const optimizationReceipt=transfer(optimize);
 assert.deepEqual(optimizationReceipt.performance_optimization,authority);
 assert.deepEqual(x.c.status().budget,{...before,study_scope:optimizationScope});
 x.reopen();
 assert.deepEqual(transfer(optimize),optimizationReceipt);
 assert.deepEqual(x.store.events({type:'qualification_study_scope_transferred'}).map(row=>row.payload),
   [oldReceipt,accepted,optimizationReceipt]);
 const next={...optimizationScope,enrollment_sha256:digest('distinct runtime continuation')};
 const extra={source_enrollment_sha256:optimizationScope.enrollment_sha256,previous_jobs:3,axes:['poll'],target_tok_s:1000};
 const second={...authority,continuation:extra,max_jobs:3,approval_id:'additional jobs',decision_ref:'Fresh scope decision'};
 const extension={...optimize,previous:optimizationScope,successor:next,approval_subject:next.enrollment_sha256,
   approval_id:second.approval_id,decision_ref:second.decision_ref,performance_optimization:second,
   matrix_approval_subject:digest('new approved runtime catalogue')};
 fails(()=>transfer(extension),'INVALID_STUDY_TRANSFER');
 const active={...confirmationScope,enrollment:optimizationScope.enrollment_sha256,performance_phase:'optimization'};
 const allocation={default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4};
 const reserveRecipe=(stage,number)=>{
   const job={job_id:digest([stage.enrollment,number]),subject:{model_sha256:authority.model_sha256}};
   x.store.appendEvent('engine_qualification_reserved',{...stage,job,number});
   return job;
 };
 const releaseRecipe=(stage,number,job)=>{
   x.store.appendEvent('engine_qualification_released',{...stage,number,job_id:job.job_id,
     uc6:{result:'passed',junit_sha256:digest(['native receipt',job.job_id])}});
 };
 x.store.appendEvent('engine_qualification_started',{...active,performance_optimization:authority,performance_study:allocation});
 for (let number=1;number<=3;number++) releaseRecipe(active,number,reserveRecipe(active,number));
 fails(()=>transfer({...extension,matrix_approval_subject:optimize.matrix_approval_subject}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...extension,performance_optimization:{...second,continuation:{...extra,previous_jobs:2}}}),
   'INVALID_STUDY_TRANSFER');
 const moved=transfer(extension);
 assert.deepEqual(x.c.status().budget,{...before,study_scope:next});
 x.reopen();
 assert.deepEqual(transfer(extension),moved);

 const thirdScope={...next,enrollment_sha256:digest('limited same-menu continuation')};
 const cumulative={source_enrollment_sha256:next.enrollment_sha256,previous_jobs:6,axes:[],target_tok_s:1000};
 const third={...authority,continuation:cumulative,max_jobs:6,
   approval_id:'six add-on jobs',decision_ref:'Approve same-menu Q2 continuation and 300000 more tokens.'};
 const continueAgain={...extension,previous:next,successor:thirdScope,approval_subject:thirdScope.enrollment_sha256,
   approval_id:third.approval_id,decision_ref:third.decision_ref,performance_optimization:third,
   matrix_approval_subject:digest('fresh approval of the same menu')};
 const activeContinuation={...active,enrollment:next.enrollment_sha256};
 x.store.appendEvent('engine_qualification_started',{...activeContinuation,performance_optimization:second,performance_study:allocation});
 for (let number=1;number<=2;number++) releaseRecipe(activeContinuation,number,reserveRecipe(activeContinuation,number));
 const pending=reserveRecipe(activeContinuation,3);
 fails(()=>transfer(continueAgain),'PENDING_STUDY_RESERVATION');
 releaseRecipe(activeContinuation,3,pending);
 fails(()=>transfer({...continueAgain,performance_optimization:{...third,max_jobs:7}}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...continueAgain,matrix_approval_subject:extension.matrix_approval_subject}),'INVALID_STUDY_TRANSFER');
 fails(()=>transfer({...continueAgain,performance_optimization:{...third,continuation:{...cumulative,previous_jobs:3}}}),
   'INVALID_STUDY_TRANSFER');
 const billed='same-study-completed-invocation';
 x.c.beginModelInvocation({...x.request(billed),tokenEstimate:1000,studyScope:next});
 x.c.completeModelInvocation(billed,{usage,outcome:'completed'});
 const current=x.c.status().budget;
 x.c.amendQualificationStudyAllowance({factory_id,budget_id:current.id,expires_at:current.expires_at,scope:next,
   previous_tokens:current.tokens,new_tokens:current.tokens+300000,operator_id:'operator',
   decision:'amend_qualification_study_token_ceiling',decision_ref:third.decision_ref},{role:'human'});
 const approved=transfer(continueAgain);
 assert.deepEqual(approved.performance_optimization,third);
 assert.deepEqual(x.c.status().budget,{...current,tokens:current.tokens+300000,study_scope:thirdScope});
 assert.equal(x.c.status().budget.spent.tokens,usage.input_tokens+usage.output_tokens);
 assert.equal(x.c.allowsStudyScope(next),false);
 assert.equal(x.c.allowsStudyScope(thirdScope),true);
 x.reopen();
 assert.deepEqual(transfer(continueAgain),approved);
 assert.deepEqual(x.store.events({type:'qualification_study_scope_transferred'}).map(row=>row.payload),
   [oldReceipt,accepted,optimizationReceipt,moved,approved]);
});
