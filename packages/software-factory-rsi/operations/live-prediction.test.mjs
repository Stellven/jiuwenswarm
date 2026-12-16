import test from 'node:test';
import assert from 'node:assert/strict';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {digest} from '../rsi/records/index.js';
import {openPrediction} from './live-prediction.mjs';

test('a verified wave releases one prediction and recovery replays the frozen decision',async t=>{
  const {controller:c}=await fixture(t);
  const seen={flash_attention:false,speculation:null};
  const recipe={...seen,flash_attention:true};
  const policy={method:'additive',revision:digest('revision')};
  const case_id=digest('case'),report_sha256=digest('manager'),decision_digest=digest('choice');
  const route={case_id,proposal_sha256:digest('initial'),max_jobs:1,executable_sha256:digest('binary'),
    prediction:{database:'/private/plan.sqlite',campaign_id:'campaign',recipes:[seen,recipe],grant:{method:policy.method}}};
  const pin=digest(route),delivery={job_id:digest('job'),request_id:'labreq-case'};
  const calls=[];
  let replayMismatch=true;
  const invoke=async input=>{
    calls.push(input.action);
    assert.deepEqual(input.recipes,[recipe]);
    if (input.action==='enroll') return {policy,plan_digest:input.plan_digest};
    if (input.action==='reserve') return {request_id:input.request_id,policy,decision_digest,recipe};
    if (input.action==='verify') return {verified:true,recipe,decision_digest,
      observation:{report_sha256,correct:true,tok_s:replayMismatch?99:42}};
  };
  const open=()=>openPrediction(c,route,pin,()=>({
    history:[{recipe:seen}],proposal:{ref:{sha256:route.proposal_sha256}}
  }),invoke);
  const predictor=await open();
  const decision=await predictor.reserve(0);
  const append=(type,id,payload)=>c.store.transaction(()=>c.store.appendEvent(type,payload,{id:id+'/'+delivery.job_id}));
  append('engine_prediction_reserved','engine-prediction-reserved',{pin,decision});
  append('engine_experiment_received','engine-experiment-received',{case_id,report_sha256,
    native_receipt:delivery,scheduler:{recipe},decision:{prediction:{decision_digest}},tok_s:42,correct:true});
  await assert.rejects(predictor.release(delivery),/verified UC6/);
  assert.deepEqual(calls,['enroll','reserve']);
  append('managed_wave_verified','managed-wave-verified',{...delivery,report_sha256});
  await assert.rejects(predictor.release(delivery),/replay mismatch/);
  assert.equal(c.store.events({type:'engine_prediction_recorded'}).length,0);
  replayMismatch=false;
  const recovered=await open();
  await recovered.release(delivery);
  await recovered.release(delivery);
  assert.deepEqual(calls,['enroll','reserve','record','verify','record','verify']);
  assert.equal(c.store.events({type:'engine_prediction_recorded'}).length,1);
});
