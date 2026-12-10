import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {createRecord,digest} from '../rsi/records/index.js';
import {control,tick} from './orchestrator.mjs';
import {guidance,triage} from './observer_triage.mjs';
import {addRepairEvidence,attachSubmission,openRepair,pollRepair,repairCases,repairHistory,stopRepair} from './repair-cases.mjs';

const cc='spark-llama-cross-build', parent='a'.repeat(64), child='b'.repeat(64);
const success={kind:'node',operation:'evaluate',inputs_sha256:'c'.repeat(64),output_path:['error'],expected:1};
const routeFor=(run_id,criterion=success)=>({run_id,task_id:'task',node_id:'inspect',finding_id:'finding',
  home:path.resolve('factory'),factoryPath:path.resolve('.'),direct:{cc,parent_release:parent,check_profile:'qualify'},success:criterion});
const admitted={kind:'admitted',ref:'request-1'};
const registered={kind:'registered',ref:'registration-1',cc,release:child,version:'1.0.4',qualification:['qualification-1']};
const result={kind:'node',ref:'worker-1',node_id:'inspect',operation:'evaluate',inputs_sha256:success.inputs_sha256,
  release:child,expected:1,actual:1,passed:true,reason:'expected 1, observed 1'};
const artifact=(c,type,content)=>c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,
  producer:{role:'orchestrator',skills:[],models:[]},payload:{artifact_type:type,content}}));
function seed(c,route,parentRelease=parent) {
  const ref=artifact(c,'rsi_diagnosis_advisory',{summary:'Precision lost in subtraction',cc_request:{why:'Count full error',cc}});
  const proposal=artifact(c,'rsi_cc_proposal',{proposal:{cc,parent_release:parentRelease,patch_sha256:digest('exact diff')}});
  openRepair(c,route,ref);
  return attachSubmission(c,route,ref,{ref:proposal,proposal_id:'proposal-'+ref.sha256.slice(0,6)});
}
async function apply(c,state,route,rows) {
  await pollRepair(c,state,route,async()=>({route_pin:digest(route),proposal_id:state.proposal_id,rows}));
  return repairCases(c).find(x=>x.case_id===state.case_id);
}

test('new diagnosis recalls an earlier case and failure goes back through the budgeted diagnosis entry point',async t=>{
  const {controller:c,open}=await fixture(t);
  const oldRoute=routeFor('older-run'), old=seed(c,oldRoute);
  const closed=await apply(c,old,oldRoute,[admitted,registered,result]);
  assert.equal(closed.next,'closed');
  const controller=open();
  control(controller,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:190000,days:7,expected:controller.status().budget.id});
  const guide=await guidance(controller,'3'),item=triage(controller,guide,()=>null).candidates[0];
  triage(controller,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  const route=routeFor(item.run_id), prompts=[];
  const services={ccRoutes:[route],refresh:async()=>({stores:1}),ccReceipt:async()=>({route_pin:digest(route),proposal_id:'new',rows:[]}),
    ccDeliver:async()=>({task_id:'task',node_id:'inspect',route_pin:digest(route),mode:'direct',proposal_id:'new'}),
    model:async({input})=>{
      prompts.push(JSON.parse(input));
      const response={finding:'Updated explanation',next_check:'Check the rounding step',
        ...(prompts.length===1 && {cc_request:{mode:'direct',cc,why:'Fix subtraction',patch:'test patch'}})};
      return {text:JSON.stringify(response),usage:{input_tokens:10,cached_input_tokens:0,output_tokens:10}};
    }};
  assert.equal((await tick(controller,'3',services)).state,'Diagnosis recorded.');
  assert.equal(prompts[0].repair_history[0].case_id,closed.case_id);
  assert.deepEqual(prompts[0].repair_history[0].evidence_ref,closed.evidence_ref);
  assert.equal((await tick(controller,'3',services)).proposal_id,'new');
  const state=repairCases(controller).find(x=>x.proposal_id==='new');
  assert.notEqual(state.case_id,old.case_id);
  const waiting=await apply(controller,state,route,[admitted,registered,...[
    {node_id:'other'},{release:parent},{operation:'other'},{expected:2},{actual:0},{inputs_sha256:digest('other')}]
    .map(changes=>({...result,...changes}))]);
  assert.equal(waiting.next,'node');
  const failure={...result,passed:false,actual:0,reason:'Fresh input still reports zero'};
  const failed=await apply(controller,waiting,route,[admitted,registered,failure]);
  assert.equal(failed.next,'diagnosis');
  assert.deepEqual(await apply(controller,waiting,route,[admitted,registered,failure]),failed);
  const resumed=open();
  assert.equal((await tick(resumed,'3',services)).state,'Diagnosis recorded.');
  assert.equal(prompts[1].case_id,state.case_id);
  assert.equal(prompts[1].previous_failure.receipt.reason,failure.reason);
  assert.equal(repairCases(resumed).find(x=>x.case_id===state.case_id).next,'evidence');
  assert.equal(repairHistory(resumed,cc).at(-1).message,failure.reason);
  assert.equal(resumed.store.events({type:'rsi_cc_proposed'}).length,1);
  const evidence={case_id:state.case_id,ref:artifact(resumed,'measurement',{value:2}),reason:'Repeated on another input'};
  assert.equal(addRepairEvidence(resumed,evidence).next,'diagnosis');
  assert.equal(addRepairEvidence(resumed,evidence).next,'diagnosis');
  stopRepair(resumed,{case_id:state.case_id,reason:'Operator stopped this investigation'});
  const stopped=open();
  assert.equal((await tick(stopped,'3',services)).state,'Watching for diagnosis requests');
  assert.equal(repairCases(stopped).find(x=>x.case_id===state.case_id).next,'stopped');
  assert.equal(prompts.length,2);
});

test('performance case needs the enrolled paired Lab comparison on the parent and child',async t=>{
  const {controller:c}=await fixture(t);
  const rule={kind:'lab',test_id:'latency',metric:'ttft',unit:'ms',baseline_arm:'base',candidate_arm:'child',
    workload:'batch',contract_sha256:digest('contract'),minimum_gain:2};
  const route=routeFor('bench',rule);
  delete route.direct;
  const state=seed(c,route,null);
  const waiting=await apply(c,state,route,[admitted,registered,result]);
  assert.equal(waiting.next,'lab');
  const receipt={task_id:'task',factory_id:c.factoryId,run_id:'bench',release_digest:digest('Lab package'),report_sha256:digest('report')};
  const content={run_id:'bench',contract_sha256:rule.contract_sha256,admitted_release_digest:receipt.release_digest,
    report_sha256:receipt.report_sha256,arm_identities:{base:{sha256:parent},child:{sha256:child}},
    comparisons:[{test_id:'latency',request:'batch',metric:'ttft',unit:'ms',direction:'lower',
      baseline:{arm:'base',value:9},candidate:{arm:'child',value:6},effect:'improved'}]};
  function report(changes) {
    const ref=artifact(c,'m2_sealed_arm_comparison',{...content,...changes});
    c.store.appendEvent('factory_report_decision',{...receipt,decision:{status:'observed',comparison_refs:[ref]}});
    return ref;
  }
  report({});
  assert.equal(waiting.parent_release,null);
  const scheduler={kind:'scheduler_parent',ref:admitted.ref,parent_release:parent};
  const pinned=await apply(c,waiting,route,[admitted,scheduler,registered]);
  assert.equal(pinned.parent_release,parent);
  assert.equal(pinned.next,'lab');
  assert.deepEqual(await apply(c,pinned,route,[admitted,scheduler,registered]),pinned);
  const measured=(release,attempt_id)=>({cc,node_id:'inspect',release,operation:'infer',attempt_id,
    evaluation_id:attempt_id+':evaluation',execution_sha256:digest(attempt_id),
    worker_result:{artifact_id:attempt_id+':result.json',sha256:digest([attempt_id,'result'])}});
  const base=measured(parent,'base-attempt'), candidate=measured(child,'child-attempt');
  const emit=(first,second)=>report({comparisons:content.comparisons.map(x=>({...x,
    baseline:{...x.baseline,capsule_execution:first},candidate:{...x.candidate,capsule_execution:second}}))});
  for (const invalid of [{...candidate,release:parent},{...candidate,execution_sha256:base.execution_sha256},
    {...candidate,attempt_id:base.attempt_id},{...candidate,worker_result:base.worker_result},{...candidate,node_id:'unrelated'},{...candidate,operation:'inspect'}]) {
    emit(base,invalid);
    assert.equal((await apply(c,pinned,route,[])).next,'lab');
  }
  const ref=emit(base,candidate);
  const closed=await apply(c,pinned,route,[]);
  assert.equal(closed.next,'closed');
  assert.deepEqual(c.store.resolve(closed.evidence_ref).payload.content.receipt.comparison_ref,ref);
});

