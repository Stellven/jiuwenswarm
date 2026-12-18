import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtemp,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {artifact} from '../integrations/m2/assess.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {digest} from '../rsi/records/index.js';
import {engineProposalSchema,engineStrategy} from './engine-improvement-guide.mjs';
import {dispatchCapabilityStrategy} from './capability-strategy.mjs';

test('the standard case dispatcher verifies the instrumented config and reuses the journal on retry',async t=>{
  const {controller:c}=await fixture(t);
  const dir=await mkdtemp(path.join(tmpdir(),'rsi-profile-'));
  t.after(()=>rm(dir,{recursive:true,force:true}));
  const config=path.join(dir,'worker.json');
  const bytes=JSON.stringify({cuda_op_probe:{schema:'ai4r-cuda-op-timer-v1',workload_id:'code_gen'}});
  await writeFile(config,bytes);
  const case_id='c'.repeat(64), report_sha256='d'.repeat(64);
  const proposal={strategy:{action:'profile',rationale:'Need CUDA coverage',validation:'Record operation timing'}};
  const evidence_ref=artifact(c,'rsi_engine_observation',{report_sha256});
  const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref]);
  const event={factory_id:c.factoryId,case_id,run_id:'engine-test',report_sha256,proposal,ref,evidence_ref};
  const enrollment={factory_id:c.factoryId,case_id,allowed_actions:['profile'],
    bindings:[{config,config_sha256:digest(bytes)}]};
  const dispatch=()=>dispatchCapabilityStrategy(c,event,{enrollment,authorized:()=>true});
  const result=await dispatch();
  assert.equal(result.continue_matrix,true);
  assert.deepEqual(result.profile_config_sha256,[digest(bytes)]);
  assert.deepEqual(await dispatch(),result);
  assert.equal(c.store.events({type:'rsi_capability_requested'}).length,1);
  assert.equal(c.store.events({type:'rsi_capability_result'}).length,1);
  await assert.rejects(dispatchCapabilityStrategy(c,{...event,report_sha256:'0'.repeat(64)},
    {enrollment,authorized:()=>true}),/immutable case proposal and report/);
  assert.equal(await dispatchCapabilityStrategy(c,event,{enrollment,authorized:()=>false}),null);
});


test('the source-owner query accepts an exact operation and shape independently of edit authorization',()=>{
  const source_query={op:'MUL_MAT',shape:[24,48,1,1]};
  const strategy={action:'source',rationale:'Read the measured static source.',validation:'Check pinned tree.',source_query};
  assert.deepEqual(engineStrategy(strategy),strategy);
  const schema=engineProposalSchema({qualification:{eligible_actions:['source']}}).properties.strategy;
  assert.equal(schema.properties.source_query.properties.shape.maxItems,4);
  assert.deepEqual(schema.not.required,['source_query','source_cc']);
  assert.equal(engineStrategy({...strategy,source_cc:{}}),null);
  assert.equal(engineStrategy({...strategy,action:'profile'}),null);
  assert.equal(engineStrategy({...strategy,source_query:{...source_query,path:'arbitrary.cu'}}),null);
  assert.equal(engineStrategy({...strategy,source_query:{...source_query,shape:[24,48,1]}}),null);
  assert.equal(engineStrategy({...strategy,source_query:{...source_query,op:'../../arbitrary'}}),null);
});

test('a bounded pinned source query reads the exact measured native receipt once and never stages edits',async t=>{
  const {controller:c}=await fixture(t);
  const factory_id=c.factoryId,case_id=digest('engine case'),report_sha256=digest('official report'),enrollment=digest('scope');
  const config_sha256=digest('config'),head_tree='a'.repeat(40),executable_sha256=digest('engine'),model_sha256=digest('pack');
  const job_id=digest('native job');
  const job={job_id,config_sha256,subject:{head_tree,executable_sha256,model_sha256},recipe:{batch:4}};
  const selection_ref=artifact(c,'rsi_matrix_selection',{selected:true});
  const managed={job_id,report_sha256,request_id:'manager request'};
  const report={gpu_uuid:'gpu-1',parity:true,stable:true,model_sha256};
  const raw=JSON.stringify(report);
  const receipt=artifact(c,'rsi_engine_experiment_receipt',{request:job,managed,report_json:raw,
    report_sha256:digest(raw),build:{head_tree,executable_sha256}},[selection_ref]);
  c.store.appendEvent('engine_qualification_reserved',{factory_id,case_id,enrollment,job,selection_ref});
  c.store.appendEvent('engine_qualification_delivery',{factory_id,case_id,enrollment,job_id,delivery:managed,response_ref:receipt});
  const evidence_ref=artifact(c,'rsi_engine_observation',{report_sha256});
  const scope={factory_id,case_id,allowed_actions:['source'],bindings:[{config:'enrolled-worker.json',config_sha256,
    subject:job.subject}],capabilities:{source:{autonomous:true}}};
  const query={op:'MUL_MAT',shape:[24,48,1,1]};
  const make=(source_query,change)=> {
    const proposal={change,strategy:{action:'source',source_query,rationale:'Read measured source.',validation:'Check tree.'}};
    return {factory_id,case_id,report_sha256,run_id:'fixture',proposal,evidence_ref,
      ref:artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref])};
  };
  let calls=0;
  const sourceAction=async(action,packet)=>{
    calls++;
    assert.equal(action,'discover');
    assert.equal(packet.route.source.parent_config,'enrolled-worker.json');
    assert.deepEqual(packet.evidence.managed,managed);
    assert.deepEqual(packet.evidence.report,report);
    assert.equal(packet.proposal,undefined);
    const asked=packet.evidence.source_query, observed=asked.shape[0]===24;
    return {schema:'factory.engine-cuda-source-inspection/1',status:observed?'static_candidates':'unavailable',
      query:asked,report_sha256,parent_head_tree:head_tree,parent_config_sha256:config_sha256,
      evidence:{job_id,measurement_sha256:digest(raw),executable_sha256,model_sha256,gpu_uuid:report.gpu_uuid,
        ...(observed && {operation:asked})},resolved_dispatch:{status:'unavailable',reason:'Runtime kernel identity unavailable'},
      candidates:observed?[{path:'ggml/src/ggml-cuda/example.cu',content:'void candidate() {}'}]:[],
      ...(!observed && {reason:'operation_shape_not_observed'})};
  };
  const dispatch=event=>dispatchCapabilityStrategy(c,event,{enrollment:scope,authorized:()=>true,sourceAction});
  const result=await dispatch(make(query,'Inspect pinned static source.'));
  assert.equal(result.status,'source_query_read');
  assert.equal(result.continuation.resolved_dispatch.status,'unavailable');
  assert.equal(result.continuation.candidates[0].content,'void candidate() {}');
  assert.equal(c.store.resolve(result.query_ref).payload.artifact_type,'rsi_factory_source_query');
  assert.deepEqual(c.store.resolve(result.query_ref).refs.slice(0,2),[receipt,selection_ref]);
  const again=await dispatch(make(query,'The same question with another rationale.'));
  assert.deepEqual(again.query_ref,result.query_ref);
  assert.equal(calls,1);
  const missing=await dispatch(make({...query,shape:[25,48,1,1]},'Check a different shape.'));
  assert.equal(missing.continuation.query_status,'unavailable');
  assert.equal(missing.continuation.reason,'operation_shape_not_observed');
  assert.deepEqual(missing.continuation.candidates,[]);
  assert.equal(calls,2);
});
