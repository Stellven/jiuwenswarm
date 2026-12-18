import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync} from 'node:child_process';
import {mkdtempSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {digest} from '../rsi/records/index.js';
import {artifact} from '../integrations/m2/assess.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {openRuntimeWave} from './prediction-wave.mjs';

test('a frozen Scheduler job survives restart and its verified measurement feeds the next wave',async t=>{
  const root=mkdtempSync(join(tmpdir(),'prediction-wave-'));
  t.after(()=>rmSync(root,{recursive:true,force:true}));
  const f=await fixture(t);
  let c=f.controller;
  const factory_id=c.factoryId,case_id=digest('case');
  const executable_sha256=digest('executable'),head_tree='a'.repeat(40),gpu_uuid='fixture';
  const pins={model_sha256:digest('model'),reference_sha256:digest('reference'),workloads_sha256:digest('suite')};
  const recipe=batch=>({flash_attention:true,speculation:{mode:'ngram-mod',lookup:8,batch,exact:false}});
  const enrollment=(i,ref)=>({
    factory_id,case_id,executable_sha256,head_tree,gpu_uuid,workloads:['decode'],
    max_jobs:1,managed:true,cross_run:true,proposal_sha256:ref.sha256,config_sha256:digest('config'),
    prediction:{database:join(root,'predictions.sqlite'),campaign_id:'fixture-'+i,recipes:[2,3,4,5].map(recipe),
      grant:{operator_id:'fixture',approval_id:'grant-'+i,method:'additive'}},
    autonomous:{planning:{schema:'rsi.engine-plan-policy/1',approval_id:'grant-'+i}}
  });
  const add=(type,payload,id)=>c.store.appendEvent(type,{factory_id,case_id,...payload},{id});
  function receive(job,tok_s,scheduler) {
    const {job_id}=job;
    const report_json=JSON.stringify({...pins,gpu_uuid,tok_s,stable:true,peak_vram_mib:100,
      samples_sha256:digest(job_id),workloads:{decode:{tok_s,ttft_ms:2,itl_p95_ms:3}},
      parity_by_workload:{decode:true}});
    const report_sha256=digest(report_json);
    const delivery={job_id,request_id:'labreq-'+job_id.slice(0,24),report_sha256};
    const response={schema:'factory.engine-experiment/1',build:{head_tree,executable_sha256,build_key:digest('build')},
      request:job,build_receipt_sha256:digest('receipt'),report_json,report_sha256,...(scheduler && {scheduler})};
    return c.store.transaction(()=>{
      const receipt=artifact(c,'rsi_engine_experiment_receipt',response,[]);
      add('engine_experiment_received',{job_id,receipt,report_sha256,...(scheduler && {decision:job.cross_run_decision,scheduler}),
        native_receipt:delivery,correct:true,tok_s},'engine-experiment-received/'+job_id);
      const source_ref=artifact(c,'rsi_engine_observation',{setup:{executable_sha256}},[receipt]);
      const key=digest(['request',job_id]);
      add('engine_improvement_requested',{key,source_ref,report_sha256,experiment:{input_pins:pins}},'request/'+key);
      const proposal={change:'Try another configuration'};
      const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[source_ref]);
      add('engine_improvement_proposed',{proposal,ref,report_sha256},'engine-improvement-result/'+key);
      return {delivery,ref};
    });
  }
  const seed=receive({factory_id,case_id,job_id:digest('seed'),recipe:recipe(2)},100);
  const first=enrollment(1,seed.ref);
  const authority={authorized:()=>true};
  await assert.rejects(openRuntimeWave(c,first),/authorization/);
  const {job}=await openRuntimeWave(c,first,authority);
  const scheduler=JSON.parse(execFileSync(process.env.RSI_MANAGED_PYTHON||'python3',
    ['-B','-c','import sys,json;from jiuwenswarm.factory.scheduler import admit_engine_experiment;print(json.dumps(admit_engine_experiment(json.load(sys.stdin))))'],
    {cwd:new URL('../../../',import.meta.url),input:JSON.stringify(job),encoding:'utf8'}));
  const {delivery,ref}=receive(job,120,scheduler);
  c=f.open();
  const resumed=await openRuntimeWave(c,first,authority);
  assert.deepEqual(resumed.job,job);
  await assert.rejects(resumed.release(delivery),/verified UC6/);
  const next=enrollment(2,ref);
  await assert.rejects(openRuntimeWave(c,next,authority),/unreleased/);
  c.store.transaction(()=>add('managed_wave_verified',delivery,'managed-wave-verified/'+job.job_id));
  await assert.rejects(resumed.release({...delivery,report_sha256:digest('foreign')}),/measurement/);
  await resumed.release(delivery);
  assert.equal((await openRuntimeWave(c,first,authority)).completed,true);
  const second=await openRuntimeWave(c,next,authority);
  assert.equal(second.job.cross_run_decision.parent_report_sha256,delivery.report_sha256);
  assert.notDeepEqual(second.job.recipe,job.recipe);
  assert.equal(c.store.events({type:'engine_prediction_recorded'}).length,1);
});
