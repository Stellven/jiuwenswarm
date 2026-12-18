import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdirSync,writeFileSync} from 'node:fs';
import {dirname,join} from 'node:path';
import {digest} from '../rsi/records/index.js';
import {artifact} from '../integrations/m2/assess.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {bindFactoryQAPolicy,caseQAInvocationKey,proveFactoryQAPolicyRepair,qaAdapterFingerprints,reconcileCaseQAPreProvider} from './case-qa-recovery.mjs';
import {pendingCaseQA,pollCaseQA} from './case-thread.mjs';
import {control} from './orchestrator.mjs';
import {providerJournal} from './provider-journal.mjs';

const usage={input_tokens:17,cached_input_tokens:3,output_tokens:8};
const fields=usage=>({prompt_tokens:usage.input_tokens,completion_tokens:usage.output_tokens,
  prompt_tokens_details:{cached_tokens:usage.cached_input_tokens}});

async function setup(t) {
  const f=await fixture(t), {controller:c}=f, factory_id=c.factoryId;
  const oldModel=process.env.RSI_DIAGNOSIS_MODEL;
  process.env.RSI_DIAGNOSIS_MODEL='fixture';
  t.after(()=>{if (oldModel===undefined) delete process.env.RSI_DIAGNOSIS_MODEL;
    else process.env.RSI_DIAGNOSIS_MODEL=oldModel;});
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:220000,days:1,expected:c.status().budget.id});
  const case_id=digest('safe QA case'),enrollment_sha256=digest('enrollment'),report_sha256=digest('report');
  const scope={id:'qa-study',case_id,enrollment_sha256};
  const state=c.status();
  c.store.appendEvent('controller_state',{...state,budget:{...state.budget,study_scope:scope}});
  c.refresh();
  const source_ref=artifact(c,'rsi_engine_observation',{report_sha256,qualification:{enrollment:enrollment_sha256}});
  const prior_ref=artifact(c,'rsi_diagnosis_advisory',{summary:'Review the verified input.'},[source_ref]);
  const route={case_id,read_only:true},factory_route_pin=digest(route),waitKey=digest('new wait');
  const wait={factory_id,case_id,key:waitKey,report_sha256,factory_route_pin,source_ref,prior_ref,
    question:'Which catalog receipt verifies the threshold?',
    engine_request:{factory_id,case_id,report_sha256,source_ref,trigger:'engine_improvement'}};
  c.store.appendEvent('case_qa_wait',wait,{id:'case-qa-wait/'+waitKey});
  const begin=(key)=>c.beginModelInvocation({key,model:'fixture',contextRefs:[source_ref],studyScope:scope,
    tokenEstimate:10000,deadline:new Date(c.now()+10000).toISOString(),limits:{timeout_ms:10000,max_output_bytes:4096}});
  const past='diagnosis/'+digest('earlier'),wire_id=digest('earlier wire').slice(0,32);
  begin(past);
  const provider=providerJournal(c,past,case_id,'diagnosis');
  provider.onProviderIntent(1,wire_id);
  provider.onProviderUsage(1,usage,{wire_id,outcome:'completed'});
  c.completeModelInvocation(past,{usage,outcome:'completed'});
  const key='case-qa/'+waitKey;
  const makeProof=(reasoning_output_tokens=4)=>{
    const timings_jsonl=JSON.stringify({request_id:wire_id,model:'fixture',outcome:'stop',tokens:fields(usage)})+'\n';
    const native_jsonl=[{type:'exec.started'},{type:'turn.completed',usage:{...usage,reasoning_output_tokens}},{type:'exec.exited'}].map(event=>
      JSON.stringify({wire_id,model:'fixture',native_event_sha256:digest('native '+event.type),event})).join('\n')+'\n';
    const snapshot={timings_sha256:digest(timings_jsonl),native_sha256:digest(native_jsonl)};
    return {key,case_id,enrollment_sha256,report_sha256,factory_route_pin,proof:{operator_id:'fixture-operator',
      host_trace_ref:'Fixture stopped ACK-before-send host and exact private PC capture.',
      adapter_sha256s:qaAdapterFingerprints(),
      pc_capture:{timings_jsonl,native_jsonl,source_sha256:digest(timings_jsonl),native_sha256:digest(native_jsonl),
        before:snapshot,after:snapshot,through_utc:new Date(c.now()).toISOString()}}};
  };
  return {c,f,wait,route,key,begin,makeProof};
}

test('operator evidence settles an expired zero-wire QA and retries exactly once on the same wait',async t=>{
  const {c,f,wait,route,key,begin,makeProof}=await setup(t);
  begin(key);
  c.markModelInvocationUnknown(key,{reason:'Fixture abort before native intent acknowledgement'});
  assert.throws(()=>reconcileCaseQAPreProvider(c,makeProof()),/expired unknown/);
  f.setNow(new Date(c.now()+12000).toISOString());
  const altered=makeProof();
  altered.proof.pc_capture.timings_jsonl=altered.proof.pc_capture.timings_jsonl.replace('"prompt_tokens":17','"prompt_tokens":18');
  altered.proof.pc_capture.source_sha256=digest(altered.proof.pc_capture.timings_jsonl);
  altered.proof.pc_capture.before.timings_sha256=altered.proof.pc_capture.source_sha256;
  assert.throws(()=>reconcileCaseQAPreProvider(c,altered),/matching authenticated PC usage/);
  for (const invalidReasoning of [usage.output_tokens+1,-1,1.5]) {
    assert.throws(()=>reconcileCaseQAPreProvider(c,makeProof(invalidReasoning)),/matching authenticated PC usage/);
  }
  assert.equal(c.refresh().modelInvocations[key].status,'outcome_unknown');
  const exact=makeProof();
  const accepted=reconcileCaseQAPreProvider(c,exact);
  assert.match(accepted.retry_key,new RegExp('^'+key+'/retry/'));
  assert.deepEqual(reconcileCaseQAPreProvider(c,exact),accepted);
  assert.equal(c.status().modelInvocations[key].status,'invalid');
  assert.deepEqual(c.status().modelInvocations[key].completion.usage,{input_tokens:0,cached_input_tokens:0,output_tokens:0});
  assert.equal(c.status().budget.spent.tokens,usage.input_tokens+usage.output_tokens);
  assert.equal(c.store.resolve(accepted.evidence_ref).payload.content.pc_capture.native_sha256,
    exact.proof.pc_capture.native_sha256);
  const moved=f.open();
  assert.equal(caseQAInvocationKey(moved,wait),accepted.retry_key);
  let calls=0;
  const options={ccRoutes:[route],factoryQA:async grant=>{
    calls++;
    const wire_id=digest('bounded QA retry wire').slice(0,32);
    grant.onProviderIntent(1,wire_id);
    grant.onProviderUsage(1,usage,{wire_id,outcome:'completed'});
    return {text:'Factory QA verified the exact catalog receipt.',usage};
  }};
  const reply=await pollCaseQA(moved,pendingCaseQA(moved),undefined,options);
  assert(reply?.resume_key);
  assert.equal(await pollCaseQA(moved,pendingCaseQA(moved),undefined,options),null);
  assert.equal(calls,1);
  assert.equal(moved.status().modelInvocations[accepted.retry_key].status,'completed');
  const providerIntents=moved.store.events({type:'diagnosis_provider_intent'}).map(row=>row.payload);
  assert.equal(providerIntents.filter(row=>row.key===accepted.retry_key).length,1);
  assert.equal(providerIntents.some(row=>row.key===key),false);
});

test('actual Factory inventory prefetch failure is durably typed before the only retry',async t=>{
  const {c,wait,route,key}=await setup(t);
  const options={ccRoutes:[route],readPolicy:()=>({status:'loaded',sha256:digest('test policy')}),
    ccLookup:async()=>{throw Error('Fixture Factory inventory unavailable');}};
  assert.equal(await pollCaseQA(c,pendingCaseQA(c),undefined,options),null);
  assert.equal(c.status().modelInvocations[key].status,'invalid');
  const retry=caseQAInvocationKey(c,wait);
  assert.notEqual(retry,key);
  const accepted=c.store.events({type:'case_qa_pre_provider_recovered'})[0].payload;
  assert.equal(c.store.resolve(accepted.evidence_ref).payload.content.reason,'factory_inventory_prefetch_failed');
  assert.equal(await pollCaseQA(c,pendingCaseQA(c),undefined,options),null);
  assert.equal(c.status().modelInvocations[retry].status,'invalid');
  assert.equal(await pollCaseQA(c,pendingCaseQA(c),undefined,options),null);
  assert.equal(c.store.events({type:'case_qa_pre_provider_recovered'}).length,1);
  assert.equal(c.store.events({type:'case_qa_pre_provider_retry_stopped'}).length,1);
});

test('operator absence cannot settle any admitted wire',async t=>{
  const {c,f,wait,key,begin,makeProof}=await setup(t);
  begin(key);
  providerJournal(c,key,wait.case_id,'factory_qa').onProviderIntent(1,digest('unsettled wire').slice(0,32));
  c.markModelInvocationUnknown(key,{reason:'Fixture transport lost usage after send'});
  f.setNow(new Date(c.now()+12000).toISOString());
  assert.throws(()=>reconcileCaseQAPreProvider(c,makeProof()),/admitted QA wire/);
  assert.equal(c.status().modelInvocations[key].status,'outcome_unknown');
  assert.equal(c.store.events({type:'case_qa_pre_provider_recovered'}).length,0);
});

test('a failed Factory QA retry earns exactly one new attempt for a verified native encoding repair',async t=>{
  const {c,f,wait,key,begin,makeProof}=await setup(t);
  const before=Buffer.from([0x41,0x92,0x42,0x0d,0x0a]), repaired=Buffer.from('A’B\n');
  const privateRoot=dirname(c.store.directory), loadedWorker=join(privateRoot,'worker.py');
  const policies=join(privateRoot,'policies');
  mkdirSync(policies);
  writeFileSync(join(policies,'factory-qa.md'),repaired);
  const verifyPolicyRepair=repair=>proveFactoryQAPolicyRepair(repair,{loadedWorker});
  const proofFor=(attempt)=>{
    const document=makeProof();
    document.key=attempt;
    document.proof.policy_repair={failed:{sha256:digest(before),bytes_base64:before.toString('base64'),offset:1,byte:146},
      repaired_sha256:digest(repaired)};
    return document;
  };
  begin(key);
  c.markModelInvocationUnknown(key,{reason:'Factory QA failed to load the old policy'});
  f.setNow(new Date(c.now()+12000).toISOString());
  const first=reconcileCaseQAPreProvider(c,makeProof());
  begin(first.retry_key);
  c.markModelInvocationUnknown(first.retry_key,{reason:'Factory QA still used the failing policy'});
  f.setNow(new Date(c.now()+12000).toISOString());
  const wrong=proofFor(first.retry_key);
  wrong.proof.policy_repair.failed.offset=2;
  assert.throws(()=>reconcileCaseQAPreProvider(c,wrong,{verifyPolicyRepair}),/did not verify/);
  const exact=proofFor(first.retry_key);
  const next=reconcileCaseQAPreProvider(c,exact,{verifyPolicyRepair});
  assert.deepEqual(reconcileCaseQAPreProvider(c,exact,{verifyPolicyRepair}),next);
  assert.equal(c.status().modelInvocations[first.retry_key].status,'invalid');
  assert.equal(c.store.resolve(next.evidence_ref).payload.content.policy_repair.repaired_sha256,digest(repaired));
  assert.equal(caseQAInvocationKey(c,wait),next.retry_key);
  assert.equal(bindFactoryQAPolicy(c,wait,next.retry_key,{status:'loaded',sha256:digest('unstaged policy')}),false);
  assert.equal(bindFactoryQAPolicy(c,wait,next.retry_key,{status:'loaded',sha256:digest(repaired)}),true);
  begin(next.retry_key);
  c.markModelInvocationUnknown(next.retry_key,{reason:'A later failure cannot reuse the same repair'});
  f.setNow(new Date(c.now()+12000).toISOString());
  assert.throws(()=>reconcileCaseQAPreProvider(c,proofFor(next.retry_key),{verifyPolicyRepair}),
    /different QA recovery proof was already accepted/);
  assert.equal(c.store.events({type:'case_qa_policy_repaired'}).length,1);
});

test('invalid native policy bytes block before the logical Factory QA intent',async t=>{
  const {c,key,route}=await setup(t);
  const opts={ccRoutes:[route],readPolicy:()=>({status:'invalid_encoding',sha256:digest('bad code page')}),
    ccLookup:async()=>{throw Error('Prefetch must wait for a readable policy');}};
  assert.equal(await pollCaseQA(c,pendingCaseQA(c),undefined,opts),null);
  assert.equal(await pollCaseQA(c,pendingCaseQA(c),undefined,opts),null);
  assert.equal(c.status().modelInvocations[key],undefined);
  assert.equal(c.store.events({type:'case_qa_policy_blocked'}).length,1);
});
