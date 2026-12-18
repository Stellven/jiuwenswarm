import test from 'node:test';
import assert from 'node:assert/strict';
import {resolve} from 'node:path';
import {digest} from '../rsi/records/index.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {control,tick} from './orchestrator.mjs';
import {guidance} from './observer_triage.mjs';
import {engineImprovementStatus,inspectEngineReport,retainEngineImprovement} from './engine-improvement.mjs';

const evidence={
  engine_id:digest('engine archive'),contract_sha256:digest('contract'),profile:'spark',release_digest:digest('release'),
  results:[{test_id:'speed',metric:'decode',value:42,unit:'tokens/s',pointer:'/body/results/0'}],
  checks:[{test_id:'quality',check:'tokens-match',verdict:'pass',pointer:'/body/checks/0'}],
};
const lineage=id=>({source_id:'fixture',report_sha256:digest('report/'+id),receipt_sha256:digest('receipt/'+id),
  run_id:id,request_id:'labreq-'+digest(id).slice(0,24)});
const usage={input_tokens:16,output_tokens:12,cached_input_tokens:0};
const change='Have the build capsule compile a pinned CUDA kernel specialization for the measured decode workload.';
const evaluation='Measure decode tokens/s for the declared context sizes and confirm token parity using the sealed quality check.';
const proposal={observation_pointer:'/body/results/0',change,evaluation};
const retain=(c,line,data)=>c.store.transaction(()=>retainEngineImprovement(c,line,data));
const start=(c,mode)=>control(c,{action:'start',mode,modeVersion:'initial',tokens:240000,days:1,expected:c.status().budget.id});
const approve=async (c,pending)=>control(c,{action:'reply',...pending,expected:c.status().budget.id,text:'approve'},await guidance(c,'3'));

test('native sealed metrics and healthy or failed checks provide verified engine observations',()=>{
  const request={admitted_release_digest:evidence.release_digest,contract_sha256:evidence.contract_sha256,
    arms:{engine:{identity:{engine_id:evidence.engine_id}}},lab_profile:'spark',
    comparison_plan:{primary:'prefill_tokens',metrics:{prefill_tokens:{unit:'tokens'}},tests:[
      {id:'prompt',arms:['engine'],measure:['prefill_tokens']},{id:'quality',arms:['engine'],check:'tokens-match'}]},
    report:{artifact:{sha256:digest('report')},outcome:'completed',lab:{name:'spark'},not_run:[],checks:[],
      results:[{test_id:'prompt',arm:'engine',metric:'prefill_tokens',unit:'tokens',value:7,report_pointer:'/body/results/0'}]}};
  assert.equal(inspectEngineReport(request).results[0].value,7);
  const mean=structuredClone(request);
  mean.comparison_plan.tests[0].measure=['decode_tokens_per_second'];
  Object.assign(mean.report.results[0],{metric:'decode_tokens_per_second',unit:'tokens/s',statistic:'mean'});
  assert.equal(inspectEngineReport(mean).results[0].aggregation,'mean');
  request.arms.stock={identity:{}};
  request.comparison_plan.tests[0].arms.push('stock');
  request.report.results.push({...request.report.results[0],arm:'stock',value:999,report_pointer:'/body/results/1'});
  assert.deepEqual(inspectEngineReport(request).results.map(row=>row.value),[7]);
  request.report.results=[];
  for (const verdict of ['pass','fail']) {
    request.report.checks=[{test_id:'quality',arm:'engine',check:'tokens-match',verdict}];
    assert.equal(inspectEngineReport(request).checks[0].verdict,verdict);
    assert.equal(inspectEngineReport(request).missing_input,null);
  }
  request.report.checks=[];
  assert.deepEqual(inspectEngineReport(request).missing_input,{test_id:'prompt',arm:'engine',metric:'prefill_tokens'});
  delete request.admitted_release_digest;
  assert.equal(inspectEngineReport(request),null);
});

test('a healthy single engine produces one measured improvement proposal after Manual approval',async t=>{
  const f=await fixture(t);
  let c=f.controller;
  const original=lineage('single-engine');
  const caseId=retain(c,original,evidence);
  assert.equal(retain(c,original,evidence),caseId);
  start(c,'Manual');
  let calls=0;
  const services={refresh:async()=>({stores:1}),model:async({input})=>{
    calls++;
    const prompt=JSON.parse(input);
    assert.equal(prompt.case_id,caseId);
    assert.match(prompt.skill,/engine report is sufficient/i);
    return {usage,text:JSON.stringify(proposal)};
  }};
  const before=await tick(c,'3',services);
  assert.equal(before.state,'Waiting for operator approval.');
  assert.equal(calls,0);
  await approve(c,before.pending);
  c=f.open();
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  const result=engineImprovementStatus(c,caseId);
  assert.equal(result.improvement_status,'proposed');
  assert.equal(result.improvement_proposal.observation.value,42);
  assert.equal(result.improvement_proposal.report_sha256,original.report_sha256);
  assert.equal(result.improvement_proposal.receipt_sha256,original.receipt_sha256);
  assert.equal(result.improvement_proposal.next_actor,'Factory operator');
  assert.equal(result.improvement_proposal.change,change);
  assert.equal(result.improvement_proposal.evaluation,evaluation);
  assert.equal((await tick(c,'3',services)).state,'Watching for diagnosis requests');
  assert.equal(calls,1);
  assert.equal(c.store.events({type:'iteration_session_opened'}).length,0);
});

test('enrolled Autonomous engine experiment reaches the Factory handoff on the same case',async t=>{
  const {controller:c}=await fixture(t);
  const line=lineage('engine-route'),native='manager-engine-run';
  const route={run_id:native,task_id:'task',node_id:'node',finding_id:'finding',factoryPath:resolve('.'),home:resolve('fixture')};
  const caseId=retain(c,line,{...evidence,native_factory_run_id:native});
  start(c,'Autonomous');
  const delivered=[];
  const services={refresh:async()=>({stores:1}),ccRoutes:[route],
    ccDeliver:async(run,packet,route_pin)=>{
      delivered.push({run,packet});
      return {proposal_id:'engine-change',mode:packet.mode,task_id:'task',node_id:'node',route_pin};
    },
    model:async()=>({usage,text:JSON.stringify({...proposal,cc_request:{mode:'indirect',cc:'engine.build',why:change}})}),
  };
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  assert.equal(engineImprovementStatus(c,caseId).improvement_status,'handoff');
  await tick(c,'3',services);
  assert.equal(delivered[0].run,native);
  assert.equal(delivered[0].packet.cc,'engine.build');
  assert.equal(engineImprovementStatus(c,caseId).improvement_status,'scheduler');
  assert.equal(c.store.events({type:'orchestration_repair_case'}).at(-1).payload.case_id,caseId);
});

test('an honestly missing sealed measurement requests evidence and a verified same-engine result resumes the case',async t=>{
  const f=await fixture(t);
  let c=f.controller;
  start(c,'Manual');
  const missing={...evidence,results:[],checks:[],missing_input:{test_id:'speed',metric:'decode',arm:'engine',workload:'p512'}};
  const caseId=retain(c,lineage('missing'),missing);
  let calls=0;
  const services={refresh:async()=>({stores:1}),model:async()=>{calls++;return {usage,text:JSON.stringify(proposal)};}};
  const step=await tick(c,'3',services);
  assert.equal(step.state,'Waiting for operator approval.');
  await approve(c,step.pending);
  assert.equal((await tick(c,'3',services)).state,'Engine evidence requested.');
  assert.equal(calls,0);
  assert.match(engineImprovementStatus(c,caseId).evidence_request.request,/measurement of decode for test speed/);
  c=f.open();
  const matching={...evidence,results:[{...evidence.results[0],arm:'engine',workload:'p512'}]};
  assert.notEqual(retain(c,lineage('other'),{...matching,engine_id:digest('other engine')}),caseId);
  assert.notEqual(retain(c,lineage('wrong-workload'),{...matching,
    results:[{...matching.results[0],workload:'p128'}]}),caseId);
  assert.equal(retain(c,lineage('verified-input'),matching),caseId);
  assert.equal(retain(c,lineage('verified-input'),matching),caseId);
  const resumed=c.store.events({type:'engine_improvement_requested'}).at(-1).payload;
  assert.equal(resumed.case_id,caseId);
  assert.equal(resumed.report_sha256,lineage('verified-input').report_sha256);
  assert.equal(c.store.events({type:'engine_input_received'}).length,1);
  assert.equal(retain(c,lineage('missing-again'),missing),caseId);
  assert.equal(c.store.events({type:'engine_case_linked'}).length,1);
});
