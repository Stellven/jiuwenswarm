import assert from 'node:assert/strict';
import {mkdir,mkdtemp,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {digest} from '../rsi/records/index.js';
import {LabArtifactSource} from './lab-artifact-source.mjs';
import {retrieveNativeEvidence} from './native-evidence-retrieval.mjs';

import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {artifact} from '../integrations/m2/assess.js';
import {qualificationRoute,loadEngineDispatch} from './qualification-wave.mjs';

async function nativeArchive(t) {
  const root=await mkdtemp(path.join(tmpdir(),'native-digest-archive-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const put=async(name,doc)=>{
    const bytes=JSON.stringify(doc), sha256=digest(bytes), shard=path.join(root,sha256.slice(0,2));
    await mkdir(shard,{recursive:true});
    await writeFile(path.join(shard,sha256),bytes);
    return {name,sha256,size:Buffer.byteLength(bytes)};
  };
  const request_id='labreq-fixture', package_id='labpkg-fixture', release_digest=digest('release');
  const engine_id=digest('engine'), job_id=digest('job'), contract=digest('contract');
  const single={tokens:[4,5,6],ttft_ms:4,itl_ms:[10,10]};
  const warm={...single,tok_s:100,timing:'client_stream',completion:{}};
  const samples=await put('engine-experiment-samples.json',{code_gen:[warm,warm]});
  const buildDoc={head_tree:'a'.repeat(40),build_key:digest('build'),executable_sha256:engine_id};
  const build=await put('engine-experiment-build.json',buildDoc);
  const trace='one diagnostic trace';
  const common={gpu_uuid:'GPU-fixture',model_sha256:digest('model'),workloads_sha256:digest('workloads')};
  const report={...common,timing:'client_stream',tok_s:100,stable:true,parity:true,parity_by_workload:{code_gen:true},
    workloads:{code_gen:{tok_s:100,ttft_ms:4}},samples_sha256:samples.sha256,reference_sha256:digest('reference'),
    first_seen:{tok_s:100,by_workload:{code_gen:100},parity_by_workload:{code_gen:true}},
    cpu_profile:{status:'measured',sampler_sha256:digest('sampler'),workloads:{code_gen:{}}},
    cuda_op_probe:{...common,status:'measured',cuda_graphs:false,workload_id:'code_gen',trace_sha256:digest(trace),
      executable_sha256:engine_id}};
  const report_json=JSON.stringify(report), report_sha256=digest(report_json);
  const measurement=await put('engine-experiment-measurement.json',{...report,executable_sha256:engine_id,
    first_seen_samples:{code_gen:[single]},cuda_op_trace:trace});
  const response=await put('engine-experiment-response.json',{delivery:{request_id,package_id,release_digest},
    build_receipt_sha256:build.sha256,build:buildDoc,report_json,report_sha256,request:{job_id}});
  const files=[measurement,samples,response,build];
  const envelope=await put('official.json',{type:'report',sender:'lab',request_id,files,body:{
    request_id,package_id,outcome:'completed',files,contract:{sha256:contract},
    admission:{decision:'admitted',request_id,package_id,release_digest,contract_sha256:contract},
    results:[{metric:'decode_tokens_per_second',test_id:'aggregate',arm:'candidate',unit:'tokens/s',
      value:100,statistic:'mean'}],
    checks:[{test_id:'stable',verdict:'pass'},{test_id:'exact_greedy_tokens_text_stop.code_gen',verdict:'pass'}],
    sections:{engine_experiment:JSON.stringify({job_id,report_sha256,executable_sha256:engine_id})},
  }});
  const source=new LabArtifactSource(root);
  const scope={report_sha256:envelope.sha256,request_id,package_id,release_digest,engine_id};
  return {source,scope,root,samples};
}

test('native evidence reconstructs the client clocks and rejects changed raw samples',async t=>{
  const {source,scope,root,samples}=await nativeArchive(t);
  const evidence=await retrieveNativeEvidence(source,scope);
  assert.equal(evidence.status,'verified');
  assert.equal(evidence.timing.decode_tok_s,100);
  assert.equal(evidence.timing.first_seen.tok_s,100);
  assert.equal(evidence.profiles.cpu.code_gen_sampled,true);
  assert.equal(evidence.profiles.cuda.graph_disabled,true);
  assert.equal(evidence.profiles.synchronized_normal_code_gen_trace.available,false);
  assert.equal((await retrieveNativeEvidence(source,{...scope,report_sha256:digest('missing')})).status,'unavailable');
  await assert.rejects(retrieveNativeEvidence(source,{...scope,request_id:'another'}),/envelope identity/);
  await writeFile(path.join(root,samples.sha256.slice(0,2),samples.sha256),'tampered');
  await assert.rejects(retrieveNativeEvidence(source,scope),/digest mismatch/);
});

test('the same native lookup after QA queues one new strategy decision and never redispatches',async t=>{
  const {source,scope,root}=await nativeArchive(t);
  const {controller:c}=await fixture(t);
  const factory_id=c.factoryId,case_id=digest('case'),file=path.join(root,'route.json');
  const allowed_actions=['predict','profile','retrieve_evidence'];
  await writeFile(file,JSON.stringify({schema:'rsi.matrix-qualification/1',factory_id,case_id,
    allowed_actions,max_jobs:2,seed:{request_id:scope.request_id},prediction_context:{expected_policy:{}},
    bindings:[],runtime_options:[],worker_root:root,factory_home:root,manager_config:root,factory_task_home:root}));
  const {pin}=qualificationRoute(file);
  const source_ref=artifact(c,'rsi_engine_observation',{...scope,evidence_refs:[],
    qualification:{enrollment:pin,eligible_actions:allowed_actions}});
  const request={factory_id,case_id,...scope,source_ref,key:digest('initial question')};
  c.store.appendEvent('engine_qualification_started',{...request,enrollment:pin},{id:'matrix-qualification-start/'+pin});
  c.store.appendEvent('engine_improvement_requested',request);
  const requests=()=>c.store.events({type:'engine_improvement_requested'}).map(row=>row.payload);
  const propose=evidence_ref=>{
    const proposal={strategy:{action:'retrieve_evidence',validation:'Verify the supplied timing.'}};
    return {factory_id,case_id,report_sha256:scope.report_sha256,evidence_ref,proposal,
      ref:artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref])};
  };
  const dispatch=loadEngineDispatch(file,{directory:root,labArtifacts:source});
  const run=proposal=>dispatch(c,proposal,{authorized:()=>true,labArtifacts:source});
  const first=propose(source_ref);
  await run(first);
  await run(first);
  assert.equal(requests().length,2);
  const investigation=requests().at(-1);
  const thread_receipt=artifact(c,'rsi_case_qa',{case_id,report_sha256:scope.report_sha256,answer:'Unavailable'});
  const resumed={...investigation,key:digest('after QA'),thread_receipt,qa_history:['factory']};
  c.store.appendEvent('engine_improvement_requested',resumed);
  const again=propose(resumed.source_ref);
  await run(again);
  await run(again);
  assert.equal(requests().length,4);
  const last=requests().at(-1);
  assert.notEqual(last.key,investigation.key);
  assert.deepEqual(last.thread_receipt,thread_receipt);
  const decision=c.store.resolve(last.source_ref).payload.content;
  assert.deepEqual(decision.qualification.eligible_actions,['predict','profile']);
  assert.equal(decision.qualification.open_question,undefined);
  assert.equal(decision.qualification.owner_evidence.status,'verified');
  assert.equal(c.store.events({type:'engine_qualification_evidence_retrieved'}).length,1);
  assert.equal(c.store.events({type:'engine_qualification_reserved'}).length,0);
});
