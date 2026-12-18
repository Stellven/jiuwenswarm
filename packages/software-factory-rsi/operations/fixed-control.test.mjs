import assert from 'node:assert/strict';
import {mkdtemp,rm,writeFile} from 'node:fs/promises';
import {tmpdir} from 'node:os';
import path from 'node:path';
import test from 'node:test';
import {artifact} from '../integrations/m2/assess.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {digest} from '../rsi/records/index.js';
import {retainMatrixReport} from './engine-improvement.mjs';
import {fixedControlDecision,fixedControlEnrollment,fixedControlSelection} from './fixed-control.mjs';

test('fixed repeats prove the original stock subject and retain distinct native ordinals',async t=>{
  const root=await mkdtemp(path.join(tmpdir(),'fixed-granite-'));
  t.after(()=>rm(root,{recursive:true,force:true}));
  const put=async (name,doc)=>{
    const file=path.join(root,name), bytes=JSON.stringify(doc);
    await writeFile(file,bytes);
    return [file,digest(bytes)];
  };
  const choices={compute:'stock',data:'stock',runtime:'stock'};
  const archivedChoices={C:'level7',D:'q4_k_m',R:'runtime-1'};
  const subject={head_tree:'a'.repeat(40),executable_sha256:digest('exe'),
    build_key:digest('build'),model_sha256:digest('model')};
  const recipe={flash_attention:true,speculation:{mode:'ngram-mod',batch:8,lookup:32,exact:false}};
  const report=digest('verified official report'), jobId=digest('original job'), caseId=digest('case');
  const gpu='GPU-fixture', workloads=digest('workload'), reference=digest('reference');
  const [config,configSha]=await put('worker.json',{root,case_id:caseId,factory_id:'factory',
    timing:'client_stream',repeats:2,first_seen:true,gpu_uuid:gpu,head_tree:subject.head_tree,
    model_sha256:subject.model_sha256,workloads_sha256:workloads,reference_sha256:reference});
  const [catalog,catalogSha]=await put('subjects.json',{case_id:caseId,factory_id:'factory',stock:archivedChoices,
    history:[{choices:archivedChoices,job_id:jobId,report_sha256:report,parity:true,stable:true,subject,recipe}],
    bindings:[{choices:{C:'level7',D:'q4_k_m'},subject,reference_sha256:reference,
      measurement:{gpu_uuid:gpu,timing:'client_stream',repeats:2}}]});
  const matrixIdentities={compute:subject,data:{pack_sha256:subject.model_sha256,reference_sha256:reference},runtime:{recipe}};
  const slots=Object.keys(choices).map((name,index)=>({name,dimension:'CDR'[index],
    options:[{name:'stock',matrix_identity:matrixIdentities[name]},{name:'challenger'}]}));
  const candidate={id:digest('stock physical row'),digest:digest('stock physical row'),features:[1]};
  const route={study_id:'approved-study',case_id:caseId,factory_id:'factory',worker_root:root,max_jobs:4,
    workloads_sha256:workloads,runtime_slot:'runtime',selection:{slots},runtime_options:[{name:'stock',recipe}],
    bindings:[{choices:{compute:'stock',data:'stock'},subject,reference_sha256:reference,config,config_sha256:configSha}],
    fixed_control:{count:2,choices,source_catalog:catalog,source_catalog_sha256:catalogSha,
      source_report_sha256:report,source_job_id:jobId},
    prediction_context:{history:[{status:'measured',parity:true,receipt_digest:report,candidate,
      comparison_digest:digest('study comparison')}]}};
  const fixed=fixedControlEnrollment(route);
  assert.deepEqual(fixed.candidate,candidate);
  assert.equal(fixed.binding.config_sha256,configSha);
  const makeDecision=async n=>{
    const selection=fixedControlSelection(route,fixed,'control-'+n);
    assert.deepEqual(selection.dimension_shape,{C:1,D:1,R:1});
    assert.equal(selection.max_combos,1);
    assert.ok(selection.slots.every(slot=>slot.options.length===1));
    const cdr_report={wave_id:selection.wave_id,deliveries_budget:1,matrix:[{choices}]};
    const [report_path,sha256]=await put('native-report-'+n+'.json',cdr_report);
    const native={cdr_report,verification:{done:true},direct:{wave_id:selection.wave_id,
      node_id:'combine_cdr',selected_count:1,report_path,artifacts:{report:{sha256}}}};
    const args={selection,native,number:n,enrollment:digest('enrollment'),taskId:'control-'+n};
    const decision=fixedControlDecision(fixed,args);
    assert.deepEqual(fixedControlDecision(fixed,args),decision);
    assert.throws(()=>fixedControlDecision(fixed,{...args,number:3}),/ordinal/);
    assert.throws(()=>fixedControlDecision(fixed,{...args,native:{...native,verification:{done:false}}}),/Factory/);
    return decision;
  };
  const [one,two]=await Promise.all([makeDecision(1),makeDecision(2)]);
  assert.equal(one.candidate_id,two.candidate_id);
  assert.equal(one.source_job_id,two.source_job_id);
  assert.notEqual(one.decision_sha256,two.decision_sha256);
  assert.ok(route.selection.slots.every(slot=>slot.options.length===2));
  assert.throws(()=>fixedControlEnrollment({...route,fixed_control:{...route.fixed_control,
    source_job_id:digest('unrelated job')}}),/historical stock measurement/);
  assert.throws(()=>fixedControlEnrollment({...route,fixed_control:{...route.fixed_control,count:5}}),/allocation/);
  await writeFile(config,'{}');
  assert.throws(()=>fixedControlEnrollment(route),/Changed fixed-control evidence/);
});


test('the same-case observer retains a fixed-control result without fabricating prediction evidence',async t=>{
  const {controller:c}=await fixture(t);
  const case_id=digest('case'), enrollment=digest('approved study enrollment');
  const choices={compute:'stock',data:'stock',runtime:'stock'}, engine_id=digest('actual executable');
  const lineage={source_id:'lab',run_id:'factory-run',request_id:'labreq-test',report_sha256:digest('official report'),
    receipt_sha256:digest('observer receipt'),receipt_id:'native receipt',package_id:'package',task_id:'task'};
  const proof={schema:'rsi.fixed-control/1',enrollment,ordinal:1,task_id:'native-task',choices,
    source_catalog_sha256:digest('catalog'),source_job_id:digest('historical job'),
    source_report_sha256:digest('historical report'),factory_report_sha256:digest('factory selected report'),
    candidate_id:digest('fixed row'),candidate_sha256:digest('fixed row'),gpu_uuid:'GPU-fixture'};
  const fixed_control={...proof,decision_sha256:digest(proof)};
  const selection_ref=artifact(c,'rsi_matrix_selection',{fixed_control});
  const proposal_ref=artifact(c,'rsi_diagnosis_advisory',{case_id});
  const report_json=JSON.stringify({gpu_uuid:proof.gpu_uuid,first_seen:{tok_s:380},samples_sha256:digest('samples'),
    workloads_sha256:digest('workloads'),reference_sha256:digest('reference')});
  const response_ref=artifact(c,'rsi_engine_experiment_receipt',{report_json});
  const job={parent_report_sha256:digest('parent'),subject:{executable_sha256:engine_id},
    matrix:{wave:1,choices,decision_sha256:fixed_control.decision_sha256,candidate_id:proof.candidate_id,
      candidate_sha256:proof.candidate_sha256}};
  const reserved={job,case_id,enrollment,number:1,proposal_ref,selection_ref,fixed_control,remaining_jobs:3,
    objective:'Replicate the fixed control',allowed_actions:['predict','prediction_cc']};
  const returned={response_ref,speed:830,first_seen_tok_s:380,parity:true};
  const evidence={engine_id,release_digest:digest('release'),profile:'bluezone-sm89',
    results:[{test_id:'aggregate',unit:'tokens/s',value:830}],checks:[]};
  assert.throws(()=>retainMatrixReport(c,lineage,evidence,{reserved,returned:{...returned,first_seen_tok_s:381}}),
    /Fixed control evidence differs/);
  assert.equal(retainMatrixReport(c,lineage,evidence,{reserved,returned}),case_id);
  assert.equal(retainMatrixReport(c,lineage,evidence,{reserved,returned}),case_id);
  const events=c.store.events({type:'engine_improvement_requested'});
  assert.equal(events.length,1);
  const observation=c.store.resolve(events[0].payload.source_ref).payload.content.qualification;
  assert.equal(observation.fixed_control.first_seen_tok_s,380);
  assert.equal(observation.fixed_control.source_report_sha256,proof.source_report_sha256);
  assert.equal(observation.analysis,undefined);
});
