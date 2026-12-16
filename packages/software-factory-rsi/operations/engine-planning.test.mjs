import assert from 'node:assert/strict';
import test from 'node:test';
import {compilePlan,proposeMenu,verifyMenu,verifyLabPriors} from './engine-planning.mjs';
import {wavePolicy,summarizeWave} from './engine-waves.mjs';
import {digest} from '../rsi/records/index.js';

const recipe=(batch,options={})=>({flash_attention:false,speculation:{mode:'ngram-simple',exact:true,lookup:8,batch,...options}});
const different=[recipe(5,{lookup:4}),recipe(5,{mode:'ngram-map-k'}),recipe(5,{exact:false}),
  {...recipe(5),flash_attention:true},{flash_attention:false,speculation:null}];
const enrollment={case_id:'case',factory_id:'factory',head_tree:'source',config_sha256:'config',
  gpu_uuid:'device',executable_sha256:'binary',prediction:{campaign_id:'next',grant:{approval_id:'this'},
    recipes:[recipe(4),recipe(5),recipe(6),recipe(7),recipe(8),...different]},
  autonomous:{planning:{schema:'rsi.engine-plan-policy/1',approval_id:'this'}}};
const row=(batch,extra={})=>({recipe:recipe(batch),report_sha256:digest(batch),instrumented:true,
  correct:true,engaged:false,...extra});

test('interpolate only comparable lookups before enrollment when the eligible set cannot fill the budget',()=>{
  const history=[row(8),row(7)];
  assert.equal(proposeMenu(enrollment,history,4).evidence.added,0);
  const {recipes,evidence}=proposeMenu(enrollment,history,6);
  assert.equal(evidence.added,1);
  assert.deepEqual(recipes.at(-1),recipe(5,{lookup:6}));
  const frozen={...enrollment,max_jobs:6,prediction:{...enrollment.prediction,recipes},
    autonomous:{planning:{...enrollment.autonomous.planning,expansion:evidence}}};
  verifyMenu(frozen,history);
  recipes[recipes.length-1]=recipe(5,{lookup:7});
  assert.throws(()=>verifyMenu(frozen,history),/shortfall/);
});

test('compile a scoped rule, replay on later observations, preserve all other interventions',()=>{
  const prefix=[row(8),row(7)];
  const {eligible,policy,summary}=compilePlan(enrollment,prefix);
  assert.deepEqual(eligible,different);
  assert.equal(summary.deferred,3);
  assert.deepEqual(policy.rules[0].witnesses.map(x=>x.batch),[8,7]);
  assert.equal(policy.replay.would_defer,0);
  const later=compilePlan(enrollment,[...prefix,row(6)]);
  assert.equal(later.policy.replay.inactive,1);
  assert.equal(summary.revision,later.summary.revision);
  assert.notEqual(summary.policy_sha256,later.summary.policy_sha256);
  assert.notEqual(summary.revision,compilePlan({...enrollment,head_tree:'other'},prefix).summary.revision);
  assert.deepEqual(compilePlan(enrollment,prefix),{eligible,policy,summary});
});
test('contrary, missing, failed, or duplicate evidence cannot exclude a family',()=>{
  for (const extra of [row(8),row(7,{correct:false}),row(7,{engaged:null}),row(7,{instrumented:false})])
    assert.equal(compilePlan(enrollment,[row(8),extra]).summary.rule_count,0);
  const contradicted=compilePlan(enrollment,[row(8),row(7),row(6,{engaged:true})]);
  assert.equal(contradicted.summary.rule_count,0);
  assert.equal(contradicted.summary.revoked,1);
  assert.equal(contradicted.policy.replay.contradictions,1);
  assert.equal(contradicted.eligible.some(x=>x.speculation?.batch===4),true);
  assert.throws(()=>compilePlan({...enrollment,autonomous:{}},[]),/approval/);
});

test('partial timer graphs cannot replace a fully attributed source parent',()=>{
  const profile=(speed,status)=>summarizeWave({request:{recipe:recipe(4)}},
    {tok_s:speed,cpu_profile:{status:'measured'},cuda_op_probe:{status,top_ops:[{}]}},true);
  assert.equal(wavePolicy([profile(321,'measured'),profile(411,'partial')]).parent.tok_s,321);
  assert.equal(wavePolicy([profile(321,'failed'),profile(411,'partial')]).parent.tok_s,411);
});

test('cross-run lessons must match the Lab winner, build failures, profile and device',()=>{
  const ctx={candidate_id:'winner',parent_sha256:'lab',gpu_uuid:enrollment.gpu_uuid,
    executable_sha256:enrollment.executable_sha256,model_sha256:'model',target_profile:'profile'};
  const failed=[{id:'failed',reason:'compiler rejected options'}];
  const campaign={...enrollment,autonomous:{lab_feedback:{profile_sha256:'trace',
    profile:{context:ctx,tier3a:{status:'completed'},tier3b:{status:'unavailable'}},
    prior:{report_sha256:'lab',winner:{id:'winner',base_commit:'rev'},build_failed:failed}}}};
  const receipt={model_id:'model',target_profile:'profile',base_commit:'rev',evidence_ids:['a','b','c','d','e','trace','lab']};
  const lessons={case_id:enrollment.case_id,report_sha256:'lab',nsys:'completed',ncu:'unavailable',
    build_failed:failed,receipts:[receipt]};
  verifyLabPriors(campaign,lessons);
  for (const delta of [{build_failed:[]},{ncu:'completed'},{receipts:[{...receipt,model_id:'other'}]}])
    assert.throws(()=>verifyLabPriors(campaign,{...lessons,...delta}),/Prior tactics/);
  assert.throws(()=>verifyLabPriors({...campaign,gpu_uuid:'other'},lessons),/Prior tactics/);
});
