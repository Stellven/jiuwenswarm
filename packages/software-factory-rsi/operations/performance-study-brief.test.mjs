import assert from 'node:assert/strict';
import test from 'node:test';
import {digest} from '../rsi/records/index.js';
import {performanceStudyBrief} from './performance-study-brief.mjs';

test('study guidance distinguishes reported controls, UC6 releases and next acquisitions',()=>{
  const factory_id='factory', case_id=digest('case'), report_sha256=digest('current report');
  const enrollment=digest('enrollment'), study_id='study';
  const scope={case_id,enrollment_sha256:enrollment,id:study_id};
  const stage=(id,performance_stage)=>({factory_id,case_id,enrollment,study_id,performance_stage,job:{job_id:id}});
  const source={id:'start'}, result_ref={id:'retrieved',sha256:digest('retrieved native evidence')};
  const reply={id:'qa',sha256:digest('qa receipt')};
  const rows={
    engine_qualification_started:[{factory_id,case_id,enrollment,study_id,source_ref:source,
      performance_study:{default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4}}],
    engine_qualification_reserved:[stage('ref1','reference'),stage('ref2','reference'),
      {...stage('foreign','stock'),case_id:digest('other case')}],
    engine_qualification_released:[{factory_id,case_id,enrollment,job_id:'ref1'}],
    engine_qualification_delivery:[{factory_id,case_id,enrollment,job_id:'ref2',
      delivery:{report_sha256,request_id:'current request'}}],
    engine_qualification_evidence_retrieved:[{factory_id,case_id,enrollment,result_ref,
      report_sha256,status:'verified'}],
    case_qa_wait:[{factory_id,case_id,report_sha256,key:'qa'},
      {factory_id,case_id,report_sha256:digest('different report'),key:'old qa'}],
    case_qa_reply:[{factory_id,case_id,key:'qa',ref:reply}],
  };
  const docs={start:{qualification:{fixed_control:{count:2}}},
    retrieved:{case_id,report_sha256,timing:{verified:true},profiles:{synchronized_normal_code_gen_trace:{available:false}}},
    qa:{case_id,report_sha256}};
  const c={factoryId:factory_id,status:()=>({budget:{study_scope:scope}}),store:{
    events:({type})=>(rows[type]??[]).map(payload=>({payload})),
    resolve:ref=>({payload:{content:docs[ref.id]}}),
  }};
  const request={case_id,report_sha256};
  const evidence={report_sha256,qualification:{enrollment,eligible_actions:['predict','profile','retrieve_evidence']}};
  const before=performanceStudyBrief(c,request,evidence);
  assert.equal(before.stage,'reference');
  assert.equal(before.next_stage_after_current_report,'stock');
  assert.equal(before.current_report.stage,'reference');
  assert.deepEqual(before.reference,{uc6_released:1,required:2});
  assert.deepEqual(before.physical_jobs_remaining,{total:14,search:10,confirmation:4});
  assert.equal(before.current_report_retrieval.synchronized_trace_available,false);
  assert.deepEqual(before.current_report_qa.completed,[{owner:'report',sha256:reply.sha256}]);
  assert.match(before.decision,/native Roofline/);
  rows.engine_qualification_released.push({factory_id,case_id,enrollment,job_id:'ref2'});
  const after=performanceStudyBrief(c,request,evidence);
  assert.equal(after.stage,'stock');
  assert.equal(after.current_report,undefined);
  assert.deepEqual(after.reference,{uc6_released:2,required:2});
  const older=digest('older report');
  const another=performanceStudyBrief(c,{...request,report_sha256:older},{...evidence,report_sha256:older});
  assert.match(another.current_report_retrieval.status,/exact report/);
  assert.equal(performanceStudyBrief(c,request,{...evidence,qualification:{enrollment:digest('foreign')}}),null);
});


test('approved successor ranker and confirmation are distinct from the predecessor measurements',()=>{
  const factory_id='factory',case_id=digest('case'),report_sha256=digest('prior released report'),id='study';
  const previous=digest('previous enrollment'),current=digest('current enrollment'),budget_id='auth';
  const scope={id,case_id,enrollment_sha256:current};
  const policy={method:'rsi_generated',revision:digest('policy')};
  const prediction_policy={policy,methods:['additive','rsi_generated','stock'],
    incumbent_method:'additive',candidate_revision:digest('candidate')};
  const cap={default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4};
  const inCase={factory_id,case_id};
  const followthrough={control_job_id:digest('Q4 control'),order:['control','candidate','candidate','control'],
    selection_rule:'best_passing_same_pack_q4_under_approved_policy'};
  const q4Pack=digest('Q4 pack');
  const reservations=['reference','reference','stock','stock','search'].map((performance_stage,i)=>({
    ...inCase,study_id:id,enrollment:previous,performance_phase:'search',performance_stage,
    job:i===0?{job_id:followthrough.control_job_id,subject:{model_sha256:q4Pack}}:{job_id:'job-'+i},
    ...(i===0 && {fixed_control:{ordinal:1}}),
  }));
  const rows={
    engine_qualification_started:[
      {...inCase,study_id:id,enrollment:previous,source_ref:{id:'first'},performance_study:cap},
      {...inCase,study_id:id,enrollment:current,source_ref:{id:'successor'},performance_study:cap,prediction_policy},
    ],
    qualification_study_scope_transferred:[{factory_id,budget_id,successor:scope,
      previous:{...scope,enrollment_sha256:previous},approval_subject:digest('approval'),followthrough}],
    engine_qualification_reserved:reservations,
    engine_qualification_released:reservations.map(row=>({...inCase,enrollment:previous,job_id:row.job.job_id})),
    engine_qualification_delivery:[{...inCase,enrollment:previous,job_id:'job-4',delivery:{report_sha256}}],
  };
  const c={factoryId:factory_id,status:()=>({budget:{id:budget_id,study_scope:scope}}),store:{
    events:({type})=>(rows[type]??[]).map(payload=>({payload})),
    resolve:ref=>({payload:{content:ref.id==='first'?{qualification:{fixed_control:{count:2}}}:{}}}),
  }};
  const evidence={report_sha256,qualification:{enrollment:current,eligible_actions:['predict','retrieve_evidence'],
    successor_release:{uc6_sha256:digest('UC6')}}};
  const brief=performanceStudyBrief(c,{case_id,report_sha256},evidence,{factorySelection:{
    current_enrollment:current,source_enrollment:previous,measurement_pack:{sha256:digest('F16 pack')}}});
  assert.deepEqual(brief.active_ranker.policy,policy);
  assert.deepEqual(brief.active_ranker.methods,prediction_policy.methods);
  assert.deepEqual(brief.physical_jobs_remaining,{total:11,search:7,confirmation:4});
  assert.equal(brief.previous_release.enrollment,previous);
  assert.equal(brief.authorized_confirmation.control_job_id,followthrough.control_job_id);
  assert.equal(brief.authorized_confirmation.q4_control_pack_sha256,q4Pack);
  assert.equal(brief.authorized_confirmation.current_report_same_pack,false);
  assert.equal(brief.current_report,undefined);
  assert.equal(brief.stage,'search');
});
