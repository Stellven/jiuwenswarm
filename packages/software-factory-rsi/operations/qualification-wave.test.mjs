import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdirSync,mkdtempSync,rmdirSync,unlinkSync,writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {digest} from '../rsi/records/index.js';
import {retainEngineImprovement} from './engine-improvement.mjs';
import {control,tick} from './orchestrator.mjs';
import {artifact} from '../integrations/m2/assess.js';
import {qualificationRecovery} from './qualify-engine.mjs';
import {standardLabCandidate} from './optimization-choices.mjs';
import {performanceStudyBrief} from './performance-study-brief.mjs';
import {routineDecisionWithinAllowance} from './routine-diagnosis-budget.mjs';
import {prepareStudyConfirmation} from './prepare-study-confirmation.mjs';
import {verifiedSuccessorSeed} from './successor-seed.mjs';
import {bestPassingConfirmation,confirmationEnrollment,confirmationOrder,nativeSearchCounterfactual} from './confirmation-study.mjs';
import {factorySelectionBrief,factorySelectionEvidence} from './factory-selection-evidence.mjs';
import {engineCaseMemory,settledEngineMemoryLookup} from './engine-case-memory.mjs';
import {nativeRetrievalPlaceholderKey} from './native-evidence-retrieval.mjs';
import {providerJournal,reconcileProviderReceipts,retireQualificationAllowance} from './provider-journal.mjs';
import {loadEngineDispatch,nextPhysicalWave,reserveCollisionRetry,retainQualificationFailure,performanceStudyState,qualificationRoute,recoverSettledInvestigation,startEngineQualification} from './qualification-wave.mjs';

test('a qualification restart preserves an unknown PC call until its exact receipt reconciles',async t=>{
  const f=await fixture(t);
  let c=f.controller;
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:220000,days:1,expected:c.status().budget.id});
  const pin=digest('approved enrollment');
  const lineage={source_id:'fixture',run_id:'fixture-run',request_id:'fixture-job',
    report_sha256:digest('report'),receipt_sha256:digest('receipt')};
  const case_id=c.store.transaction(()=>retainEngineImprovement(c,lineage,{
    engine_id:digest('engine'),release_digest:digest('release'),profile:'fixture',qualification:{enrollment:pin,remaining_jobs:2},
    results:[],checks:[],
  }));
  const requests=()=>c.store.events({type:'engine_improvement_requested'}).map(e=>e.payload);
  const request=requests()[0],key='diagnosis/'+request.key,wire_id=digest('wire').slice(0,32),revision=digest('new adapter');
  c.beginModelInvocation({key,model:'fixture',contextRefs:[request.source_ref],tokenEstimate:1000,
    deadline:new Date(c.now()+30000).toISOString(),limits:{timeout_ms:30000,max_output_bytes:4096}});
  providerJournal(c,key,case_id,'diagnosis').onProviderIntent(1,wire_id);
  c.markModelInvocationUnknown(key,{reason:'Connection closed before provider usage arrived'});
  c=f.open();
  recoverSettledInvestigation(c,{case_id},revision,pin);
  assert.equal(requests().length,1);
  const native={wire_id,model:'fixture',native_event_sha256:digest('native event'),event:{type:'turn.completed',
    usage:{input_tokens:100,cached_input_tokens:12,output_tokens:17}}};
  reconcileProviderReceipts(c,{key,timings:[native]});
  recoverSettledInvestigation(c,{case_id},revision,digest('different enrollment'));
  assert.equal(requests().length,1);
  recoverSettledInvestigation(c,{case_id},revision,pin);
  c=f.open();
  recoverSettledInvestigation(c,{case_id},revision,pin);
  const [first,next]=requests();
  assert.equal(requests().length,2);
  assert.equal(first.case_id,next.case_id);
  assert.deepEqual(next.source_ref,first.source_ref);
  assert.equal(next.retry_adapter_sha256,revision);
  assert.equal(c.status().budget.spent.tokens,117);
  assert.equal(c.store.events({type:'engine_investigation_retried'}).length,1);
});


test('a historical schema rejection without its reply can be corrected only once',async t=>{
  const f=await fixture(t);
  let c=f.controller;
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:220000,days:1,expected:c.status().budget.id});
  const pin=digest('sealed research case');
  const case_id=c.store.transaction(()=>retainEngineImprovement(c,{source_id:'test',run_id:'run',request_id:'request',
    report_sha256:digest('report'),receipt_sha256:digest('receipt')},
  {engine_id:digest('engine'),qualification:{enrollment:pin,eligible_actions:['predict']},results:[],checks:[]}));
  const requests=()=>c.store.events({type:'engine_improvement_requested'}).map(e=>e.payload);
  const invalid=request=>{
    const key='diagnosis/'+request.key,wire=digest(key).slice(0,32);
    const usage={input_tokens:100,cached_input_tokens:12,output_tokens:17};
    c.beginModelInvocation({key,model:'fixture',contextRefs:[request.source_ref],tokenEstimate:1000,
      deadline:new Date(c.now()+30000).toISOString(),limits:{timeout_ms:30000,max_output_bytes:4096}});
    const journal=providerJournal(c,key,case_id,'diagnosis');
    journal.onProviderIntent(1,wire);
    journal.onProviderUsage(1,usage,{wire_id:wire,outcome:'completed'});
    c.completeModelInvocation(key,{usage,outcome:'invalid'});
    c.store.appendEvent('orchestration_invalid',{factory_id:c.factoryId,key:request.key,reason:'invalid-strategy'});
  };
  const first=requests()[0];
  invalid(first);
  recoverSettledInvestigation(c,{case_id},digest('first adapter correction'),pin);
  const replacement=requests()[1];
  assert.deepEqual(replacement.strategy_correction,{original_key:first.key,reason:'invalid-strategy',
    original_reply:'unavailable for this attempt',issues:[]});
  assert.deepEqual(replacement.source_ref,first.source_ref);
  invalid(replacement);
  c=f.open();
  recoverSettledInvestigation(c,{case_id},digest('another adapter change'),pin);
  assert.equal(requests().length,2);
  assert.equal(c.status().budget.spent.tokens,234);
});

test('performance actions advance on releases and reservations share the study cap across enrollments',()=>{
  const factory_id='factory',case_id=digest('case'),study_id='granite-study';
  const warmup=['predict','profile','retrieve_evidence'];
  const limits={default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4};
  const route={factory_id,case_id,study_id,performance_study:limits,
    allowed_actions:[...warmup,'prediction_cc','source','cc_create','planner_change']};
  const rows={engine_qualification_started:[],engine_qualification_reserved:[],engine_qualification_released:[]};
  const c={factoryId:factory_id,store:{events:({type})=>rows[type].map(payload=>({payload}))}};
  const enrollment=digest('first'),continued=digest('continued'),confirmation=digest('confirmation');
  rows.engine_qualification_started.push({...route,enrollment});
  const reserve=(job_id,performance_stage,pin=enrollment,performance_phase='search')=>{
    rows.engine_qualification_reserved.push({factory_id,case_id,study_id,enrollment:pin,
      performance_phase,performance_stage,job:{job_id}});
  };
  const release=(job_id,pin=enrollment)=>{
    rows.engine_qualification_released.push({factory_id,case_id,enrollment:pin,job_id});
  };
  let state=performanceStudyState(c,route);
  assert.equal(state.stage,'reference');
  assert.deepEqual(state.allowedActions,warmup);
  assert.equal(state.remaining,12);
  reserve('control-1','reference'); reserve('control-2','reference');
  release('control-1'); release('control-2',continued);
  assert.equal(performanceStudyState(c,route).stage,'reference');
  release('control-2');
  state=performanceStudyState(c,route);
  assert.equal(state.stage,'stock');
  assert.deepEqual(state.nextActions,warmup);
  reserve('stock-1','stock'); release('stock-1');
  reserve('stock-2','stock');
  state=performanceStudyState(c,route);
  assert.deepEqual(state.allowedActions,warmup);
  assert.deepEqual(state.nextActions,route.allowed_actions);
  release('stock-2');
  state=performanceStudyState(c,route);
  assert.equal(state.stage,'search');
  assert.deepEqual(state.allowedActions,route.allowed_actions);
  for(let i=0;i<8;i++) reserve('search-'+i,'search',continued);
  reserve('search-7','search',continued); // idempotent physical job identity
  reserve('irrelevant','search',digest('other study'));
  rows.engine_qualification_reserved.at(-1).study_id='other-study';
  assert.equal(performanceStudyState(c,route).remaining,0);
  const matched={...route,performance_phase:'confirmation'};
  assert.equal(performanceStudyState(c,matched).remaining,4);
  for(let i=0;i<4;i++) reserve('confirm-'+i,'confirmation',confirmation,'confirmation');
  assert.equal(performanceStudyState(c,matched).remaining,0);
  assert.throws(()=>performanceStudyState(c,{...route,performance_study:{...limits,max_lab_jobs:17}}),/limits or case/);
  assert.throws(()=>performanceStudyState(c,{study_id,case_id}),/limits or case/);
});


test('a blocking model invocation prevents physical reservation before the Factory CLI',async t=>{
  const home=mkdtempSync(join(tmpdir(),'rsi-physical-guard-'));
  const factory_id='factory',case_id=digest('case'),report_sha256=digest('report');
  const file=join(home,'enrollment.json');
  t.after(()=>{unlinkSync(file);rmdirSync(home);});
  writeFileSync(file,JSON.stringify({schema:'rsi.matrix-qualification/1',factory_id,case_id,max_jobs:1,
    allowed_actions:['predict'],seed:{request_id:'seed'},prediction_context:{expected_policy:{}},
    bindings:[],runtime_options:[],worker_root:home,factory_home:home,manager_config:home,factory_task_home:home}));
  const {pin}=qualificationRoute(file);
  let blockingReads=0;
  const c={factoryId:factory_id,hasBlockingModelInvocation:()=>{blockingReads++;return true;},store:{
    db:{prepare:()=>({get:id=>id==='matrix-qualification-start/'+pin ? {payload:'{}'} : undefined})},
    events:()=>[],resolve:()=>({payload:{content:{report_sha256,qualification:{enrollment:pin}}}}),
  }};
  const dispatch=loadEngineDispatch(file,{});
  await assert.rejects(dispatch(c,{factory_id,case_id,report_sha256,evidence_ref:{sha256:digest('evidence')},
    proposal:{strategy:{action:'predict'}}},{authorized:()=>true}),/Resolve outstanding model invocation/);
  assert.equal(blockingReads,1);
});


test('the live study tick repairs a queued native retrieval before considering another model turn',async t=>{
  const f=await fixture(t), c=f.controller;
  const prev=process.env.RSI_DIAGNOSIS_RUNTIME;
  process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';
  t.after(()=>{if (prev===undefined) delete process.env.RSI_DIAGNOSIS_RUNTIME; else process.env.RSI_DIAGNOSIS_RUNTIME=prev;});
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:220000,days:1,expected:c.status().budget.id});
  const case_id=digest('case'), enrollment=digest('retired enrollment'), oldKey=digest('lost provider');
  const studyScope={id:'fixed-native-study',case_id,enrollment_sha256:digest('current enrollment')};
  const oldRef=artifact(c,'rsi_engine_observation',{qualification:{enrollment}});
  c.store.appendEvent('engine_qualification_started',{factory_id:c.factoryId,case_id,enrollment,source_ref:oldRef});
  c.store.appendEvent('engine_improvement_requested',{factory_id:c.factoryId,case_id,key:oldKey,source_ref:oldRef});
  const invocation='diagnosis/'+oldKey, wire_id=digest('old wire').slice(0,32);
  c.beginModelInvocation({key:invocation,model:'fixture',contextRefs:[oldRef],tokenEstimate:1000,
    deadline:new Date(c.now()+30000).toISOString(),limits:{timeout_ms:30000,max_output_bytes:4096}});
  providerJournal(c,invocation,case_id,'diagnosis').onProviderIntent(1,wire_id);
  c.markModelInvocationUnknown(invocation,{reason:'Synthetic lost receipt'});
  const oldBudget=c.status().budget;
  f.setNow(new Date(c.now()+31000).toISOString());
  retireQualificationAllowance(c,{factory_id:c.factoryId,case_id,enrollment_sha256:enrollment,key:invocation,
    wire_id,budget_id:oldBudget.id,decision:'retire_qualification_allowance_with_unknown_usage',decision_ref:'fixture approval',
    study:{...studyScope,tokens:1000000}});
  control(c,{action:'start',mode:'Autonomous',modeVersion:c.store.events({type:'orchestration_mode'}).at(-1)?.id??'initial',tokens:1000000,days:1,expected:oldBudget.id});

  const report_sha256=digest('native report');
  const evidence_ref=artifact(c,'rsi_engine_observation',{report_sha256,qualification:{enrollment:studyScope.enrollment_sha256}});
  const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:{strategy:{action:'retrieve_evidence'}}},[evidence_ref]);
  const proposal={factory_id:c.factoryId,case_id,report_sha256,evidence_ref,ref,
    proposal:{strategy:{action:'retrieve_evidence'}}};
  c.store.appendEvent('engine_improvement_proposed',proposal);
  const key=nativeRetrievalPlaceholderKey(proposal);
  c.store.appendEvent('engine_improvement_requested',{factory_id:c.factoryId,case_id,source_ref:evidence_ref,
    report_sha256,key,trigger:'engine_improvement'},{id:'qualification-investigation/'+key});
  let attempted=0;
  const scope=c.status().budget.study_scope;
  const result=await tick(c,'3',{studyScope,refresh:async()=>({stores:1}),
    model:async()=>{throw Error('The stale placeholder must not start another model turn');},
    engineDispatch:async (controller,observed,{authorized})=>{
      assert.equal(controller,c);
      assert.equal(observed.ref.sha256,ref.sha256);
      assert.deepEqual(scope,studyScope);
      assert.equal(authorized(),true);
      attempted++;
      return {state:'Verified evidence recovered for the fixed control.'};
    }});
  assert.equal(attempted,1);
  assert.equal(result.state,'Verified evidence recovered for the fixed control.');
  assert.equal(c.status().budget.spent.model_calls,0);

  // A completed menu-only retrieval can be upgraded with a different native owner.
  const selectorProposal={strategy:{action:'retrieve_evidence',validation:'Read the exact ranking predicate and source digest.'}};
  const selectorRef=artifact(c,'rsi_diagnosis_advisory',{improvement:selectorProposal},[evidence_ref]);
  c.store.appendEvent('engine_improvement_proposed',{...proposal,ref:selectorRef,proposal:selectorProposal});
  const selectorResult=await tick(c,'3',{studyScope,refresh:async()=>({stores:1}),
    model:async()=>{throw Error('Evidence-only recovery must precede any model turn');},
    engineDispatch:async (controller,observed,{authorized,selectorEvidenceOnly,pendingRetrievals})=>{
      assert.equal(controller,c);
      assert.equal(observed.ref.sha256,selectorRef.sha256);
      assert.equal(authorized(),true);
      assert.equal(selectorEvidenceOnly,true);
      assert(pendingRetrievals.some(row=>row.key===key));
      return {state:'Verified selector predicate attached.',evidenceAdded:true};
    }});
  assert.equal(selectorResult.state,'Verified selector predicate attached.');
  assert.equal(c.status().budget.spent.model_calls,0);
});


test('confirmation order is balanced ABBA and cannot quietly become ABAB',()=>{
  const order=confirmationOrder(2);
  assert.deepEqual(order,['control','candidate','candidate','control']);
  const performance_confirmation={repeats_per_arm:2,order,control_job_id:digest('control'),
    candidate_job_id:digest('candidate'),policy:{method:'rsi_generated',revision:digest('revision')}};
  const route={performance_phase:'confirmation',performance_study:{confirmation_jobs:4},max_jobs:4,
    allowed_actions:['predict'],performance_confirmation};
  assert.deepEqual(confirmationEnrollment(route),performance_confirmation);
  assert.throws(()=>confirmationEnrollment({...route,performance_confirmation:{...performance_confirmation,
    order:['control','candidate','control','candidate']}}),/equal matched repeats/);
});

test('a successor reuses one exact verified QA recovery only through its same-grant scope transfer',async t=>{
  const {controller:c}=await fixture(t);
  const factory_id=c.factoryId,case_id=digest('case'),previous=digest('previous'),pin=digest('successor');
  const route={case_id,study_id:'study'};
  const report_sha256=digest('observed report'),key=digest('wait');
  c.store.appendEvent('engine_qualification_started',{factory_id,case_id,enrollment:previous,study_id:route.study_id});
  c.store.appendEvent('engine_qualification_qa_restart',{factory_id,case_id,enrollment:previous,key,report_sha256});
  const ref=artifact(c,'case_qa_receipt',{case_id,key,report_sha256,answer:'Retained QA'});
  c.store.appendEvent('case_qa_reply',{factory_id,case_id,key,ref,resume_key:digest('resumed')});
  assert.equal(qualificationRecovery(c,route,pin),null);
  c.store.appendEvent('qualification_study_scope_transferred',{factory_id,budget_id:c.status().budget.id,
    previous:{id:route.study_id,case_id,enrollment_sha256:previous},successor:{id:route.study_id,case_id,enrollment_sha256:pin}});
  assert.equal(qualificationRecovery(c,route,pin).enrollment,previous);
  assert.equal(qualificationRecovery(c,{case_id},pin),null);
  assert.equal(qualificationRecovery(c,{...route,study_id:'other'},pin),null);
});


test('a physical native counterfactual can use only a distinct Q4 challenger in the exact frozen menu',()=>{
  const route={performance_native_counterfactual:true,selection:{slots:[{dimension:'D',options:[
    {name:'stock',matrix_identity:{format:'Q4_K_M',pack_sha256:digest('Q4')}}]}]}};
  const candidate=(id,data,anchor=false)=>({candidate:{id,digest:digest(id)},anchor,choices:{compute:'stock',data,runtime:id}});
  const baseline=candidate('baseline','stock',true), learned=candidate('learned','stock'), native=candidate('native','stock');
  const decision={decision_digest:digest('decision'),subject_sha256:digest('immutable menu'),
    strategy:{policy:{method:'rsi_generated'}},boundary:{native_selected_ids:['baseline','native'],menu:[baseline,learned,native]}};
  const paired=nativeSearchCounterfactual(route,decision,'learned');
  assert.equal(paired.candidate.id,'native');
  assert.equal(paired.source_decision_sha256,decision.decision_digest);
  assert.equal(paired.source_snapshot_sha256,decision.subject_sha256);
  assert.equal(nativeSearchCounterfactual(route,decision,'native'),null);
  decision.boundary.menu[2]=candidate('native','q2');
  assert.equal(nativeSearchCounterfactual(route,decision,'learned'),null);
  decision.boundary.menu.pop();
  assert.equal(nativeSearchCounterfactual(route,decision,'learned'),null);
});


test('the highest passing same-pack Q4 candidate wins confirmation eligibility',()=>{
  const factory_id='factory',case_id=digest('case'),study_id='study',enrollment=digest('enrollment');
  const scope={factory_id,case_id,study_id,enrollment};
  const policy={method:'rsi_generated',revision:digest('candidate revision')};
  const pack=digest('Q4');
  const route={case_id,study_id,selection:{slots:[{dimension:'D',options:[{name:'stock',
    matrix_identity:{format:'Q4_K_M',pack_sha256:pack}}]}]}};
  const reserved=(id,model_sha256,performance_stage='search')=>({...scope,performance_stage,
    ...(performance_stage==='reference' && {fixed_control:{}}),selection_ref:{id},
    job:{job_id:id,subject:{model_sha256},matrix:{candidate_id:id,decision_sha256:digest(id)}}});
  const jobs=[reserved('control',pack,'reference'),reserved('less',pack),reserved('winner',pack),
    reserved('better-q2',digest('Q2')),reserved('failing',pack)];
  const released=(job_id,speed,parity=true)=>({...scope,job_id,observation:{status:'measured',speed,parity},
    uc6:{result:'passed',junit_sha256:digest(job_id)}});
  const releases=[released('less',856),released('winner',870),released('better-q2',900),released('failing',890,false)];
  const c={factoryId:factory_id,store:{events:({type})=>(type==='engine_qualification_reserved'?jobs:releases)
    .map(payload=>({payload})),resolve:({id})=>({payload:{content:{cdr_report:{prediction:{strategy:{policy},
      decision_digest:digest(id),selected_candidate_ids:[id]}}}}})}};
  assert.equal(bestPassingConfirmation(c,route,'control',policy),'winner');
  assert.throws(()=>bestPassingConfirmation(c,route,'better-q2',policy),/preregistered Q4/);
});


test('a retained native delivery exposes every eligible estimate and only its frozen case history',async t=>{
  const {controller:c}=await fixture(t);
  const factory_id=c.factoryId,case_id=digest('case'),enrollment=digest('study'),wave=5;
  const candidate=i=>({id:digest('candidate id '+i),digest:digest('candidate '+i)});
  const menu=Array.from({length:19},(_,i)=>({candidate:candidate(i),choices:{runtime:'mode '+i},
    native_forecast_tok_s:i+3,native_priority:25-i,anchor:false,sealed_options:[{do_not_expose:'private env'}]}));
  const observations=[{candidate:candidate(25),status:'measured',receipt_digest:digest('prior report'),speed:13,parity:true}];
  const decision_digest=digest('decision'),comparison_digest=digest('comparison');
  const selected=menu[13],job_id=digest('job'),pack_sha256=digest('measured pack');
  selected.sealed_options.push({dimension:'D',option:'fp16',identity:{format:'f16',pack_sha256}});
  const additive={method:'additive',revision:digest('additive')};
  const generated={method:'rsi_generated',revision:digest('generated')};
  const exactRule={name:'chronological_passing_forecast_replay',min_mean_gain:0.02,must_win_majority:true};
  const job={job_id,case_id,factory_id,subject:{model_sha256:pack_sha256},matrix:{wave,decision_sha256:decision_digest,candidate_id:selected.candidate.id,
    candidate_sha256:selected.candidate.digest,choices:selected.choices}};
  const selection=artifact(c,'rsi_matrix_selection',{verification:{done:true},cdr_report:{prediction:{
    decision_digest,selected_candidate_ids:[selected.candidate.id],
    strategy:{schema:'factory.matrix-prediction-strategy/1',policy:additive,approved_policies:[additive,generated],
      requested_incumbent:'additive',incumbent:'additive',reason:'The recorded selection reason',rule:exactRule,passing_count:4,
      ranking_objective:'parity_passing_decode_tok_s',folds:[{report_sha256:observations[0].receipt_digest,training_count:3}],
      policy_errors:{additive:{mean_error:0.06089,fold_errors:[0.06089]},
        rsi_generated:{mean_error:0.042,fold_errors:[0.042]}},unavailable:{}},
    boundary:{comparison_digest,menu,boundary_number:3,native_selected_ids:[selected.candidate.id],
      snapshot:{context:{case_id},observations}}
  }}});
  const delivery={task_id:'engine-wave-'+job_id,request_id:'request',package_id:'package',
    release_digest:digest('release'),report_sha256:digest('official report')};
  const report_json=JSON.stringify({tok_s:16,model_sha256:pack_sha256,parity:true,stable:true});
  const receipt=artifact(c,'rsi_engine_experiment_receipt',{request:job,managed:delivery,report_json,
    report_sha256:digest(report_json)},[selection]);
  c.store.appendEvent('engine_matrix_reservation',{factory_id,key:'matrix-wave/fixture'},{id:'matrix-lab-job/'+job_id});
  c.store.appendEvent('engine_qualification_reserved',{factory_id,case_id,enrollment,number:wave,job,
    candidate:selected.candidate,comparison_digest,selection_ref:selection},{id:'matrix-wave/fixture'});
  c.store.appendEvent('engine_qualification_delivery',{factory_id,case_id,enrollment,job_id,delivery,
    speed:16,parity:true,response_ref:receipt},{id:'matrix-delivered/'+job_id});
  const scope={...delivery,case_id,qualification:{enrollment,wave,selection,receipt}};
  const data=factorySelectionEvidence(c,scope), brief=factorySelectionBrief(data);
  assert.equal(brief.menu_complete,true);
  assert.equal(brief.menu.length,19);
  assert.equal(brief.menu[13][4],16);
  assert.equal(brief.menu[13][7],true);
  assert.deepEqual(data.menu_pages[4].map(row=>row.native_forecast_tok_s),[19,20,21]);
  assert.equal(brief.history[0].receipt_sha256,observations[0].receipt_digest);
  assert.equal(brief.current_measurement.report_sha256,delivery.report_sha256);
  assert.equal(brief.current_measurement.tok_s,16);
  assert.equal(brief.ranking_diagnostics,undefined);
  const turn=factorySelectionBrief(data,{includeDecisionDetails:true});
  assert.deepEqual(turn.measurement_pack,{sha256:pack_sha256,format:'f16',option:'fp16'});
  assert.deepEqual(turn.ranking_diagnostics.approved_policies,[additive,generated]);
  assert.deepEqual(turn.ranking_diagnostics.rule,exactRule);
  assert.equal(turn.ranking_diagnostics.reason,'The recorded selection reason');
  assert.equal(turn.ranking_diagnostics.policy_errors.rsi_generated.mean_error,0.042);
  assert.equal(turn.ranking_diagnostics.folds[0].report_sha256,observations[0].receipt_digest);
  assert(!JSON.stringify(data).includes('private env'));
  assert.throws(()=>factorySelectionEvidence(c,{...scope,case_id:digest('other case')}),/differs from the requested case/);
  assert.throws(()=>factorySelectionEvidence(c,{...scope,report_sha256:digest('other report')}),/differs from the requested case/);
  assert.throws(()=>factorySelectionEvidence(c,{...scope,qualification:{...scope.qualification,selection:receipt}}),
    /differs from the requested case/);
  const authorizedEnrollment=digest('successor'), budget_id='active-budget', studyId='study';
  const study_scope={id:studyId,case_id,enrollment_sha256:authorizedEnrollment};
  const successor_release={previous_enrollment:enrollment,job_id,request_id:scope.request_id,
    report_sha256:scope.report_sha256,selection,uc6_sha256:digest('released UC6')};
  const qualification={enrollment:authorizedEnrollment,successor_release};
  const source_ref=artifact(c,'rsi_engine_observation',{qualification});
  c.store.appendEvent('engine_qualification_started',{factory_id,case_id,enrollment:authorizedEnrollment,source_ref},
    {id:'matrix-qualification-start/'+authorizedEnrollment});
  c.store.appendEvent('engine_qualification_released',{factory_id,case_id,enrollment,number:wave,job_id,selection_ref:selection,
    request_id:scope.request_id,observation:{candidate:selected.candidate,status:'measured',speed:16,parity:true,
      receipt_digest:scope.report_sha256,comparison_digest},uc6:{result:'passed',junit_sha256:successor_release.uc6_sha256}},
    {id:'matrix-release/'+job_id});
  c.store.appendEvent('qualification_study_scope_transferred',{factory_id,budget_id,
    previous:{...study_scope,enrollment_sha256:enrollment},successor:study_scope});
  const controller={factoryId:factory_id,store:c.store,status:()=>({budget:{id:budget_id,study_scope}})};
  const predecessor=factorySelectionEvidence(controller,{...scope,qualification});
  assert.equal(predecessor.source_enrollment,enrollment);
  assert.equal(predecessor.current_enrollment,authorizedEnrollment);
  assert.deepEqual(factorySelectionBrief(predecessor).menu,brief.menu);
  assert.throws(()=>factorySelectionEvidence(controller,{...scope,qualification:{...qualification,
    successor_release:{...successor_release,uc6_sha256:digest('unrelated UC6')}}}),/exact UC6 release/);

  const source=artifact(c,'rsi_engine_observation',scope,[receipt,selection]);
  const request={factory_id,case_id,key:digest('physical engine case look-up'),trigger:'engine_improvement',
    report_sha256:scope.report_sha256,source_ref:source};
  c.store.appendEvent('engine_improvement_requested',request);
  const found=engineCaseMemory(c,request);
  assert.equal(found.data.status,'verified_engine_case_history');
  assert.equal(found.data.physical_count,1);
  assert.deepEqual(found.data.history[0].measurement_ref,receipt);
  assert.equal(found.data.history[0].tok_s,16);
  assert.equal(found.data.history[0].forecast_minus_actual_tok_s,null);
  assert.equal(found.data.chronological_replay.folds.length,1);
  assert.equal(engineCaseMemory(c,request,{caseId:digest('unrelated case')}),null);
  const lookup=artifact(c,'rsi_diagnosis_lookup',{name:'search_rsi_memory',query:'prior engine residuals',
    data:{status:'target_unknown'}},[source]);
  const correction={...request,strategy_correction:{original_key:request.key}};
  assert.deepEqual(settledEngineMemoryLookup(c,correction,c.store.resolve(lookup)),found);
  assert.equal(settledEngineMemoryLookup(c,{...correction,report_sha256:digest('different report')},c.store.resolve(lookup)),null);
});


test('a successor starts once from the exact transferred native release and refuses changed JUnit bytes',async t=>{
  const {controller:c}=await fixture(t);
  const directory=mkdtempSync(join(tmpdir(),'rsi-successor-seed-'));
  const evidenceDirectory=join(directory,'managed-evidence');
  mkdirSync(evidenceDirectory);
  const junit=join(evidenceDirectory,'uc6.xml'), file=join(directory,'enrollment.json');
  t.after(()=>{unlinkSync(junit);unlinkSync(file);rmdirSync(evidenceDirectory);rmdirSync(directory);});
  const junitBytes='<testsuite><testcase name="test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry"/></testsuite>';
  writeFileSync(junit,junitBytes);
  const factory_id=c.factoryId,case_id=digest('successor case'),study_id='granite-study';
  const previous=digest('previous'),request_id='released-request',report_sha256=digest('native envelope');
  const candidate={id:digest('variant'),digest:digest('variant')}, engine_id=digest('engine');
  const decision_digest=digest('frozen decision'),job_id=digest('physical job');
  const job={job_id,matrix:{wave:5,candidate_id:candidate.id,decision_sha256:decision_digest,choices:{compute:'stock'}},
    subject:{executable_sha256:engine_id}};
  const route={schema:'rsi.matrix-qualification/1',factory_id,case_id,study_id,max_jobs:3,allowed_actions:['predict'],
    seed:{request_id,report_sha256},prediction_context:{methods:['additive','rsi_generated','stock'],
      expected_policy:{method:'matrix_adaptive',revision:digest('policy')}},bindings:[],runtime_options:[],
    worker_root:directory,factory_home:directory,manager_config:file,factory_task_home:directory,objective:'Successor measurement'};
  writeFileSync(file,JSON.stringify(route));
  const {pin}=qualificationRoute(file);
  const scope={factory_id,case_id,study_id,enrollment:previous};
  c.store.appendEvent('engine_qualification_started',scope);
  const selection_ref=artifact(c,'rsi_matrix_selection',{cdr_report:{prediction:{decision_digest,
    selected_candidate_ids:[candidate.id]}}});
  const comparison_digest=digest('same workload');
  c.store.appendEvent('engine_qualification_reserved',{...scope,job,candidate,number:5,selection_ref,comparison_digest});
  const delivery={job_id,factory_home:directory,request_id,report_sha256,engine_id,package_id:'package',release_digest:digest('release')};
  const report_json=JSON.stringify({tok_s:820,parity:true,stable:true});
  const response_ref=artifact(c,'rsi_engine_experiment_receipt',{request:job,managed:delivery,report_json,report_sha256:digest(report_json)});
  c.store.appendEvent('engine_qualification_delivery',{...scope,job_id,delivery,response_ref,speed:820,parity:true});
  const source_ref=artifact(c,'rsi_engine_observation',{report_sha256,engine_id,qualification:{enrollment:previous,wave:5,
    selection:selection_ref,receipt:response_ref,analysis:{measured_tok_s:820}}});
  const key=digest('old request');
  c.store.appendEvent('engine_improvement_requested',{...scope,key,request_id,report_sha256,source_ref});
  const proposal_ref=artifact(c,'rsi_diagnosis_advisory',{improvement:{report_sha256}},[source_ref]);
  c.store.appendEvent('engine_qualification_released',{...scope,number:5,job_id,request_id,selection_ref,proposal_ref,
    observation:{status:'measured',speed:820,parity:true,candidate,comparison_digest,receipt_digest:report_sha256},
    uc6:{result:'passed',test:'test_bluezone_user_case_e2e.py::test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry',
      junit:'uc6.xml',junit_sha256:digest(junitBytes),evidence:{case_id,request_id,report_sha256,engine_id,
        improvement_ref:proposal_ref.sha256,package_id:delivery.package_id,release_digest:delivery.release_digest}}});
  c.store.appendEvent('qualification_study_scope_transferred',{factory_id,budget_id:c.status().budget.id,
    previous:{id:study_id,case_id,enrollment_sha256:previous},successor:{id:study_id,case_id,enrollment_sha256:pin}});
  const start=startEngineQualification(c,file,{directory});
  assert.equal(start.key,digest([pin,key,source_ref]));
  assert.deepEqual(startEngineQualification(c,file,{directory}),start);
  const retained=c.store.resolve(start.source_ref).payload.content.qualification;
  assert.equal(retained.successor_release.wave,5);
  assert.deepEqual(retained.successor_release.receipt,response_ref);
  assert.deepEqual(retained.eligible_actions,['predict']);
  assert.deepEqual(retained.analysis,{measured_tok_s:820});
  writeFileSync(junit,'changed');
  assert.throws(()=>verifiedSuccessorSeed(c,route,pin,directory),/evidence bytes differ/);
});


test('an authenticated terminal collision stays charged and retries the exact logical boundary at a new case wave',async t=>{
  const f=await fixture(t), base=f.controller;
  const directory=mkdtempSync(join(tmpdir(),'rsi-physical-wave-')), file=join(directory,'enrollment.json');
  t.after(()=>{unlinkSync(file);rmdirSync(directory);});
  const case_id=digest('granite-case'), study_id='granite-study';
  const {factoryId}=base;
  const route={schema:'rsi.matrix-qualification/1',factory_id:factoryId,case_id,study_id,max_jobs:2,allowed_actions:['predict'],
    seed:{request_id:'seed'},prediction_context:{expected_policy:{method:'rsi_generated'}},bindings:[],runtime_options:[],
    worker_root:directory,factory_home:directory,manager_config:file,factory_task_home:directory,
    performance_study:{default_waves:2,search_job_limit:7,max_lab_jobs:11,confirmation_jobs:4}};
  writeFileSync(file,JSON.stringify(route));
  const {pin}=qualificationRoute(file);
  const c={factoryId,store:base.store,now:()=>base.now(),allowsStudyScope:()=>true,
    status:()=>({budget:{study_scope:{id:study_id,case_id,enrollment_sha256:pin}}})};
  const scope={factory_id:factoryId,case_id,study_id,performance_phase:'search'};
  for(let wave=1;wave<=5;wave++) {
    c.store.appendEvent('engine_qualification_reserved',{...scope,number:wave,
      enrollment:digest('earlier enrollment'),job:{job_id:digest(['earlier job',wave]),matrix:{wave}}});
  }
  c.store.appendEvent('engine_qualification_reserved',{...scope,case_id:'different-case',study_id:'different-study',
    number:92,job:{job_id:digest('other case'),matrix:{wave:92}}});
  const packet={factory_id:factoryId,case_id,matrix:{wave:1,choices:{compute:'learned',data:'q2',runtime:'stock'}},
    proposal_sha256:digest('retained proposal')};
  const job={...packet,job_id:digest(packet)};
  const selection_ref=artifact(c,'rsi_matrix_selection',{candidate:'earned'},[]);
  const prior={...scope,enrollment:pin,number:1,job,selection_ref};
  c.store.appendEvent('engine_qualification_reserved',prior);
  const failure={job_id:job.job_id,factory_id:factoryId,case_id,task_id:'engine-wave-'+job.job_id,
    request_id:'exact-request',terminal_message_id:'exact-terminal',release_digest:digest('release'),
    request_sha256:digest(job),state:'failed',classification:'scheduler_wave_collision',retryable:true,proof:{wave:1}};
  assert.throws(()=>retainQualificationFailure(c,route,prior,{status:'verified_terminal_failure',
    failure:{...failure,factory_id:'other'}}),/exact reserved job/);
  const result={status:'verified_terminal_failure',failure};
  const retained=retainQualificationFailure(c,route,prior,result);
  assert.deepEqual(retainQualificationFailure(c,route,prior,result),retained);
  assert.equal(nextPhysicalWave(c,case_id),6);
  assert.equal(performanceStudyState(c,route).remaining,1);
  const retry=reserveCollisionRetry(c,route,pin,prior,retained,()=>true);
  assert.equal(retry.number,1);
  assert.equal(retry.physical_wave,6);
  assert.deepEqual(retry.job.matrix,{...job.matrix,wave:6});
  assert.equal(retry.job.proposal_sha256,job.proposal_sha256);
  assert.deepEqual(retry.selection_ref,prior.selection_ref);
  assert.notEqual(retry.job.job_id,job.job_id);
  assert.equal(retry.retry_of,job.job_id);
  assert.deepEqual(reserveCollisionRetry(c,route,pin,prior,retained,()=>true),retry);
  assert.equal(performanceStudyState(c,route).remaining,0);
  assert.equal(retry.remaining_jobs,0);
  assert.equal(nextPhysicalWave(c,case_id),7);
  assert.equal(c.store.events({type:'engine_qualification_failed'}).length,1);
  assert.equal(c.store.events({type:'engine_qualification_released'}).length,0);
  assert.equal(c.store.events({type:'engine_qualification_reserved'}).filter(({payload:row})=>row.enrollment===pin).length,2);
  const report_sha256=digest('retry measurement');
  c.store.appendEvent('engine_qualification_started',{...scope,enrollment:pin},{id:'matrix-qualification-start/'+pin});
  c.store.appendEvent('engine_qualification_delivery',{delivery:{report_sha256}},
    {id:'matrix-delivered/'+retry.job.job_id});
  c.store.appendEvent('engine_qualification_released',{...scope,enrollment:pin,number:1,physical_wave:6,
    job_id:retry.job.job_id,uc6:{result:'passed'}},{id:'matrix-release/'+retry.job.job_id});
  const evidence_ref=artifact(c,'rsi_engine_observation',{report_sha256,qualification:{enrollment:pin}},[]);
  const dispatch=loadEngineDispatch(file,{directory});
  const completed=await dispatch(c,{case_id,report_sha256,evidence_ref,proposal:{strategy:{action:'predict'}}},
    {authorized:()=>true});
  assert.equal(completed.done,true);
  assert.equal(completed.qualification_enrollment,pin);
  assert.equal(completed.qualification_incomplete,true);
  assert.equal(c.store.events({type:'engine_qualification_released'}).length,1);

});

test('a separately authorized same-pack confirmation retains the best verified native default and actual generated arms',async t=>{
  const {controller:c}=await fixture(t);
  const directory=mkdtempSync(join(tmpdir(),'rsi-same-pack-'));
  const settings=join(directory,'native.json'), differentSettings=join(directory,'other.json');
  const confirmationFile=join(directory,'confirmation.json'), otherEnrollment=join(directory,'other-enrollment.json');
  t.after(()=>{unlinkSync(settings);unlinkSync(differentSettings);unlinkSync(confirmationFile);unlinkSync(otherEnrollment);rmdirSync(directory);});
  const case_id=digest('comparison case'), study_id='same-pack', factory_id=c.factoryId;
  const pack=digest('Q2 pack'), otherPack=digest('Q4 pack'), workloads_sha256=digest('workloads');
  const pin=digest('active search enrollment'), previous=digest('earlier default enrollment');
  const config={gpu_uuid:'gpu-1',timing:'client_stream',workloads_sha256,repeats:3,first_seen:false};
  const protocol=JSON.stringify(config), alternate=JSON.stringify({...config,repeats:4});
  writeFileSync(settings,protocol);
  writeFileSync(differentSettings,alternate);
  const primary={executable_sha256:digest('engine'),model_sha256:pack};
  const secondary={...primary,executable_sha256:digest('other engine')};
  const binding=(compute,config,config_sha256,subject)=>({choices:{compute,data:'q2'},config,config_sha256,subject});
  const bindings=[binding('engine',settings,digest(protocol),primary),
    binding('other',differentSettings,digest(alternate),secondary)];
  const choiceNames=['r2','r3','r4','r5','other'];
  const runtime_options=choiceNames.map(name=>({name,recipe:{mode:name}}));
  const source={pin,route:{case_id,study_id,factory_id,max_jobs:8,performance_phase:'search',
    bindings,runtime_options,runtime_slot:'runtime',workloads_sha256,allowed_actions:['predict','prediction_cc'],
    performance_study:{default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4},
    selection:{slots:[{dimension:'D',options:[{name:'q2',matrix_identity:{pack_sha256:pack}},
      {name:'stock',matrix_identity:{pack_sha256:otherPack}}]}]}}};
  const scope={factory_id,case_id,study_id,performance_phase:'search'};
  const policy={method:'rsi_generated',revision:digest('generated revision')};
  const stock={method:'stock',revision:digest('stock revision')};
  const budget={...c.status().budget,study_scope:{id:study_id,case_id,enrollment_sha256:pin}};
  c.store.appendEvent('controller_state',{...c.status(),budget});
  c.store.appendEvent('qualification_study_scope_transferred',{...scope,
    budget_id:budget.id,phase:'search',successor:{enrollment_sha256:pin},candidate_revision:policy.revision,approval_subject:digest('old Q4 grant'),
    followthrough:{control_job_id:digest('preapproved Q4 arm'),selection_rule:'best_passing_same_pack_q4_under_approved_policy',
      order:['control','candidate','candidate','control']}});
  const put=(name,{speed,stage='search',enrollment=pin,method=policy,stable=true,parity=true,
    packPin=pack,runtime='r2',sealedBinding=bindings[0],wave=1,...other})=>{
    const job_id=digest(name), candidate={id:digest(name+' candidate'),digest:digest(name+' subject')};
    const decision_digest=digest(name+' decision'), comparison_digest=digest('shared comparison');
    const job={job_id,subject:{...sealedBinding.subject,model_sha256:packPin},config_sha256:sealedBinding.config_sha256,
      recipe:runtime_options.find(x=>x.name===runtime).recipe,matrix:{candidate_id:candidate.id,
        decision_sha256:decision_digest,wave,choices:{data:'q2',compute:sealedBinding.choices.compute,runtime}}};
    const selection_ref=artifact(c,'rsi_matrix_selection',{cdr_report:{prediction:{strategy:{policy:method},
      boundary:{native_selected_ids:method.method==='stock'?[candidate.id]:[]},decision_digest,
      selected_candidate_ids:[candidate.id]}}});
    const req={...scope,enrollment,performance_stage:stage};
    c.store.appendEvent('engine_qualification_reserved',{...req,job,candidate,selection_ref,comparison_digest,...other});
    const report_sha256=digest(name+' native report'),request_id=name+' request';
    const delivery={job_id,request_id,report_sha256};
    const report_json=JSON.stringify({...config,model_sha256:packPin,parity,stable,tok_s:speed});
    const response_ref=artifact(c,'rsi_engine_experiment_receipt',
      {request:job,managed:delivery,report_json,report_sha256:digest(report_json)},[selection_ref]);
    c.store.appendEvent('engine_qualification_delivery',{...req,job_id,delivery,response_ref,speed,parity:parity&&stable});
    c.store.appendEvent('engine_qualification_released',{...req,job_id,request_id,selection_ref,
      observation:{status:'measured',speed,parity:parity&&stable,candidate,receipt_digest:report_sha256},
      uc6:{result:'passed',junit_sha256:digest('Junit '+name)}});
    return job_id;
  };
  put('Q4 reference A',{speed:850,stage:'reference',fixed_control:{},packPin:otherPack,enrollment:previous,method:stock});
  put('Q4 reference B',{speed:851,stage:'reference',fixed_control:{},packPin:otherPack,enrollment:previous,method:stock});
  const control=put('best default',{speed:958,stage:'stock',enrollment:previous,method:stock,wave:3});
  const weaker=put('weaker default',{speed:954,stage:'stock',enrollment:previous,method:stock,runtime:'r3'});
  const candidate=put('best genuine generated',{speed:961,runtime:'r4',wave:11});
  put('unstable generated',{speed:1000,stable:false});
  put('additive fallback',{speed:1030,method:{method:'additive',revision:digest('additive')}});
  put('generated in inactive enrollment',{speed:1040,enrollment:previous});
  put('operator-selected default',{speed:1050,method:stock,dispatch_authority:'operator_same_menu_native_comparison'});
  put('generated parity failure',{speed:1060,parity:false,runtime:'r5'});
  put('different measured protocol',{speed:1070,sealedBinding:bindings[1],runtime:'other'});
  put('different pack generated',{speed:1090,packPin:otherPack});
  const amendment={selection_rule:'best_default_vs_generated_same_pack',model_sha256:pack,
    order:['control','candidate','candidate','control'],operator_id:'operator',approval_id:'exact approval',
    decision_ref:'distinct approved pack comparison'};
  const prepared=prepareStudyConfirmation(c.store,source,control,'best',directory,amendment);
  assert.deepEqual(prepared.matched.confirmation_amendment,amendment);
  assert.deepEqual(prepared.matched.performance_confirmation,{control_job_id:control,candidate_job_id:candidate,
    repeats_per_arm:2,order:amendment.order,policy,search_enrollment_sha256:pin});
  assert.deepEqual(prepared.matched.allowed_actions,['predict']);
  assert.deepEqual(prepared.arms.map(arm=>arm.source_job_id),[control,candidate]);
  assert.throws(()=>prepareStudyConfirmation(c.store,source,weaker,'best',directory,amendment),/best verified native default/);
  assert.throws(()=>prepareStudyConfirmation(c.store,source,control,'best',directory,
    {...amendment,order:['control','candidate','control','candidate']}),/four-job order/);
  assert.throws(()=>prepareStudyConfirmation(c.store,source,control,'best',directory),/preregistered control/);

  // The already-started enrollment predates confirmation metadata in its start event.
  const route={...prepared.matched,schema:'rsi.matrix-qualification/1',factory_home:directory,worker_root:directory,
    manager_config:settings,prediction_context:{expected_policy:policy}};
  const bytes=JSON.stringify(route), enrollment=digest(bytes);
  writeFileSync(confirmationFile,bytes);
  writeFileSync(otherEnrollment,JSON.stringify({...route,objective:'different sealed file'}));
  c.store.appendEvent('controller_state',{...c.status(),budget:{...budget,study_scope:{id:study_id,case_id,enrollment_sha256:enrollment}}});
  c.refresh();
  const fixedSource=artifact(c,'rsi_engine_observation',{qualification:{fixed_control:{count:2}}});
  c.store.appendEvent('engine_qualification_started',{...scope,enrollment:previous,source_ref:fixedSource,
    performance_study:route.performance_study});
  c.store.appendEvent('engine_qualification_started',{...scope,enrollment,source_ref:fixedSource,
    performance_study:route.performance_study,performance_phase:'confirmation',prediction_policy:{policy}});
  c.store.appendEvent('qualification_study_scope_transferred',{...scope,phase:'confirmation',budget_id:budget.id,
    previous:{id:study_id,case_id,enrollment_sha256:pin},successor:{id:study_id,case_id,enrollment_sha256:enrollment},
    approval_subject:enrollment,approval_id:amendment.approval_id,operator_id:amendment.operator_id,
    decision_ref:amendment.decision_ref,candidate_revision:policy.revision,confirmation_amendment:amendment});
  const request={case_id,report_sha256:route.seed.report_sha256};
  const evidence={report_sha256:request.report_sha256,qualification:{enrollment,eligible_actions:['predict']}};
  const initial=performanceStudyBrief(c,request,evidence,{confirmationFile});
  assert.equal(initial.active_ranker,undefined);
  assert.equal(initial.authorized_confirmation,undefined);
  assert.equal(initial.active_confirmation.historical_confirmation.status,'superseded by the active human approval');
  assert.equal(initial.active_confirmation.model_sha256,pack);
  assert.deepEqual(initial.active_confirmation.human_scope,{budget_id:budget.id,enrollment_sha256:enrollment,
    approval_subject:enrollment,approval_id:amendment.approval_id,operator_id:amendment.operator_id,decision_ref:amendment.decision_ref});
  assert.deepEqual(initial.active_confirmation.source_arms.map(row=>[row.physical_wave,row.request_id,row.report_sha256]),[
    [3,'best default request',digest('best default native report')],
    [11,'best genuine generated request',digest('best genuine generated native report')],
  ]);
  assert.ok(initial.active_confirmation.source_arms.every(row=>row.uc6_sha256 && row.measurement_ref));
  assert.deepEqual(initial.active_confirmation.next_expected,{ordinal:1,arm:'control',state:'awaiting reservation'});
  assert.throws(()=>performanceStudyBrief(c,request,evidence,{confirmationFile:otherEnrollment}),/exact human-approved enrollment/);

  const currentJob=digest('first scheduled confirmation'),currentReport=digest('first confirmation report');
  const current={...scope,enrollment,performance_stage:'confirmation',performance_phase:'confirmation',job:{job_id:currentJob}};
  c.store.appendEvent('engine_qualification_reserved',{...current,number:1,physical_wave:13});
  c.store.appendEvent('engine_qualification_delivery',{...current,job_id:currentJob,
    delivery:{request_id:'first confirmation request',report_sha256:currentReport}});
  const report={case_id,report_sha256:currentReport};
  const review=performanceStudyBrief(c,report,{...evidence,report_sha256:currentReport},{confirmationFile});
  assert.deepEqual(review.active_confirmation.uc6_released,[]);
  assert.equal(review.active_confirmation.current_pending.status,'Lab report received; UC6 pending');
  assert.equal(review.active_confirmation.current_pending.physical_wave,13);
  assert.deepEqual(review.active_confirmation.next_after_pending,{ordinal:2,arm:'candidate'});
  const compact=routineDecisionWithinAllowance({padding:'avoidable '.repeat(4000),performance_study:review},28000);
  assert.ok(compact.compacted);
  assert.deepEqual(JSON.parse(compact.input).performance_study.active_confirmation,review.active_confirmation);
  c.store.appendEvent('engine_qualification_released',{...current,job_id:currentJob,
    observation:{receipt_digest:currentReport},uc6:{result:'passed'}});
  const after=performanceStudyBrief(c,report,{...evidence,report_sha256:currentReport},{confirmationFile});
  assert.equal(after.active_confirmation.current_pending,null);
  assert.deepEqual(after.active_confirmation.next_expected,{ordinal:2,arm:'candidate',state:'awaiting reservation'});
});


test('optimization has its own four-slot and absolute twenty-job caps without enlarging original phases',()=>{
  const factory_id='factory',case_id=digest('one case'),study_id='q2-test',enrollment=digest('optimize');
  const cap={default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4};
  const route={factory_id,case_id,study_id,performance_study:cap,performance_phase:'optimization',
    performance_optimization:{max_jobs:4},allowed_actions:['predict','profile','source']};
  const original=['reference','reference','stock','stock',...Array(8).fill('search'),...Array(4).fill('confirmation')];
  const line=(performance_stage,n)=>({factory_id,case_id,study_id,enrollment,performance_stage,
    performance_phase:['confirmation','optimization'].includes(performance_stage)?performance_stage:'search',
    job:{job_id:digest('job '+n)}});
  const jobs=original.map(line);
  const releases=jobs.map(row=>({factory_id,case_id,enrollment,job_id:row.job.job_id}));
  const states={engine_qualification_reserved:jobs,engine_qualification_released:releases};
  const c={factoryId:factory_id,store:{events:({type})=>(states[type]??[]).map(payload=>({payload}))}};
  assert.equal(performanceStudyState(c,route).stage,'optimization');
  assert.equal(performanceStudyState(c,route).remaining,4);
  assert.equal(performanceStudyState(c,{...route,performance_phase:'confirmation'}).remaining,0);
  assert.equal(performanceStudyState(c,{...route,performance_phase:'search'}).remaining,0);
  jobs.push(line('optimization',16),line('optimization',17),line('optimization',18));
  assert.equal(performanceStudyState(c,route).remaining,1);
  const continuation={...route,performance_optimization:{max_jobs:3,continuation:{previous_jobs:3}}};
  assert.equal(performanceStudyState(c,continuation).remaining,3);
  jobs.push(line('optimization',19));
  assert.equal(performanceStudyState(c,route).remaining,0);
  assert.equal(performanceStudyState(c,continuation).remaining,2);
  jobs.push(line('optimization',20),line('optimization',21));
  assert.equal(performanceStudyState(c,continuation).remaining,0);

  const successor=digest('unchanged menu continuation');
  const chained={...route,performance_optimization:{max_jobs:6,
    continuation:{previous_jobs:6,source_enrollment_sha256:enrollment,axes:[],target_tok_s:1000}}};
  assert.equal(performanceStudyState(c,chained,successor).remaining,6);
  const stale={...chained,performance_optimization:{...chained.performance_optimization,
    continuation:{...chained.performance_optimization.continuation,previous_jobs:3}}};
  assert.throws(()=>performanceStudyState(c,stale,successor),/cumulative prior reservations/);
  for (let n=22;n<28;n++) jobs.push({...line('optimization',n),enrollment:successor});
  assert.equal(performanceStudyState(c,chained,successor).remaining,0);
});

test('paired Lab handoff accepts only the first verified passing release strictly above the target',()=>{
  const route={performance_optimization:{continuation:{target_tok_s:1000}}};
  const release=(speed,parity=true,result='passed')=>({observation:{status:'measured',speed,parity},uc6:{result}});
  const misses=[release(1000),release(1080,false),release(1045,true,'failed'),release(Infinity)];
  assert.equal(standardLabCandidate(route,misses),null);
  const first=release(1000.01);
  assert.equal(standardLabCandidate(route,[...misses,first,release(1030)]),first);
  assert.equal(standardLabCandidate({performance_optimization:{}},[first]),null);
});

test('optimization keeps the fourth slot for a real alternative and never opens an anchor-only boundary',async t=>{
  const {controller:base}=await fixture(t),directory=mkdtempSync(join(tmpdir(),'rsi-optimization-exhausted-'));
  const file=join(directory,'enrollment.json');
  t.after(()=>{unlinkSync(file);rmdirSync(directory);});
  const factory_id=base.factoryId,case_id=digest('exhaustion case'),study_id='Q2-study',model=digest('Q2-only');
  const pack={dimension:'D',identity:{pack_sha256:model}},candidate=id=>({id:digest(id),digest:digest(id)});
  const datum=candidate('last fresh option'),anchor=candidate('retained control'),proofRef={id:'seal',sha256:digest('seal')};
  const authority={model_sha256:model,max_jobs:4,source_confirmation_enrollment_sha256:digest('verified ABBA'),
    approval_id:'operator approval',operator_id:'operator',decision_ref:'exact approved optimization'};
  const matrixApproval=digest('native pinned campaign');
  const report_sha256=digest('last verified native report'),config_sha256=digest('native worker config');
  const subject={model_sha256:model,head_tree:'a'.repeat(40),executable_sha256:digest('native engine')};
  const engineReport={parity:true,stable:true,gpu_uuid:'gpu-fixture',model_sha256:model,workloads_sha256:digest('workloads')};
  const report_json=JSON.stringify(engineReport);
  const reportDigest=digest(report_json);
  const route={factory_id,case_id,study_id,schema:'rsi.matrix-qualification/1',max_jobs:4,approval_subject:matrixApproval,
    performance_phase:'optimization',performance_optimization:authority,
    performance_study:{default_waves:2,search_job_limit:12,max_lab_jobs:16,confirmation_jobs:4},
    seed:{request_id:'seed'},worker_root:directory,factory_home:directory,factory_task_home:directory,manager_config:file,
    selection:{dimension_shape:{C:2,D:1,R:6},parent_winner:{data:'q2'}},
    bindings:[{subject,config:'worker.json',config_sha256}],runtime_options:[],capabilities:{source:{autonomous:true}},
    optimization_evidence:{unseen_menu_rows:3,baseline:{receipt:proofRef},arms:[{},{}]},
    allowed_actions:['predict','profile','source','cc_create','retrieve_evidence'],
    prediction_context:{history:[{candidate:anchor}],expected_policy:{method:'matrix_adaptive',revision:digest('policy')}}};
  writeFileSync(file,JSON.stringify(route));
  const {pin}=qualificationRoute(file),budget={id:'budget',study_scope:{id:study_id,case_id,enrollment_sha256:pin}};
  const c={factoryId:factory_id,store:base.store,now:()=>base.now(),allowsStudyScope:()=>true,status:()=>({budget})};
  c.store.appendEvent('qualification_study_scope_transferred',{factory_id,budget_id:budget.id,phase:'optimization',
    successor:{id:study_id,case_id,enrollment_sha256:pin},performance_optimization:authority,matrix_approval_subject:matrixApproval});
  c.store.appendEvent('engine_qualification_started',{factory_id,case_id,study_id,enrollment:pin,
    performance_study:route.performance_study},{id:'matrix-qualification-start/'+pin});
  const append=(row,measured=true)=>{
    c.store.appendEvent('engine_qualification_reserved',row);
    if (measured)c.store.appendEvent('engine_qualification_released',{factory_id,case_id,enrollment:row.enrollment,
      job_id:row.job.job_id,observation:{speed:970,parity:true,...(row.report_sha256 && {receipt_digest:row.report_sha256})},uc6:{result:'passed'}},{id:'matrix-release/'+row.job.job_id});
  };
  const scope={factory_id,case_id,study_id};
  for(let i=0;i<16;i++) {
    const stage=i<2?'reference':i<4?'stock':i<12?'search':'confirmation';
    append({...scope,enrollment:digest('older '+stage),performance_stage:stage,
      performance_phase:i<12?'search':'confirmation',
      job:{job_id:digest('older '+i),matrix:{candidate_id:i<4?anchor.id:digest('older '+i)}}});
  }
  let newest;
  for(let i=1;i<=3;i++) {
    const selected=i===3?datum:candidate('already measured '+i);
    const decision_digest=digest('frozen '+i),job_id=digest('Q2 '+i);
    const menu=[{anchor:true,candidate:anchor,choices:{data:'q2'},sealed_options:[pack]},
      {anchor:false,candidate:selected,choices:{data:'q2'},sealed_options:[pack]}];
    const selection_ref=artifact(c,'rsi_matrix_selection',{verification:{done:true},cdr_report:{prediction:{
      decision_digest,selected_candidate_ids:[anchor.id,selected.id],boundary:{menu}}}},[]);
    newest={...scope,enrollment:pin,performance_phase:'optimization',performance_stage:'optimization',number:i,
      selection_ref,...(i===3 && {report_sha256}),
      job:{job_id,subject,config_sha256,recipe:{batch:4},matrix:{candidate_id:selected.id,decision_sha256:decision_digest,wave:i+16}}};
    append(newest);
  }
  const delivery={report_sha256,request_id:'native request',job_id:newest.job.job_id};
  const response_ref=artifact(c,'rsi_engine_experiment_receipt',{request:newest.job,managed:delivery,build:subject,
    report_json,report_sha256:reportDigest},[newest.selection_ref]);
  c.store.appendEvent('engine_qualification_delivery',{...scope,enrollment:pin,job_id:newest.job.job_id,delivery,response_ref},
    {id:'matrix-delivered/'+newest.job.job_id});
  const source=artifact(c,'rsi_engine_observation',{report_sha256,qualification:{enrollment:pin,selection:newest.selection_ref}},[]);
  c.store.appendEvent('engine_improvement_requested',{...scope,report_sha256,source_ref:source});
  const proposal=(action,evidence_ref,options={})=>{
    const improvement={report_sha256,strategy:{action,rationale:'Investigate native Q2',
      validation:'Run the exact eligible action',...options}};
    return {factory_id,case_id,run_id:'native',report_sha256,evidence_ref,
      ref:artifact(c,'rsi_diagnosis_advisory',{improvement},[evidence_ref]),proposal:improvement};
  };
  const predict=proposal('predict',source);
  const nativeQueries=[];
  const dispatch=loadEngineDispatch(file,{directory,matrixPrepare:()=>assert.fail('An exact frozen menu needs no native call'),
    sourceAction:async(action,{route:owner,evidence})=>{
      assert.equal(action,'discover');
      const query=evidence.source_query;
      if (!query) return {schema:'factory.engine-source-discovery/1',candidates:[]};
      nativeQueries.push(query);
      assert.equal(evidence.managed.report_sha256,report_sha256);
      return {schema:'factory.engine-cuda-source-inspection/1',status:'static_candidates',query,report_sha256,
        parent_head_tree:subject.head_tree,parent_config_sha256:owner.config_sha256,
        evidence:{job_id:newest.job.job_id,measurement_sha256:reportDigest,executable_sha256:subject.executable_sha256,
          gpu_uuid:engineReport.gpu_uuid,model_sha256:model,workloads_sha256:engineReport.workloads_sha256,operation:query},
        resolved_dispatch:{status:'unavailable'},candidates:[{path:'ggml/src/test.cu',content:'void static_site() {}'}]};
    }});
  assert.deepEqual(await dispatch(c,predict,{authorized:()=>true}),{state:'Same-case investigation queued.'});
  assert.deepEqual(await dispatch(c,predict,{authorized:()=>true}),{state:'Same-case investigation queued.'});
  const requests=c.store.events({type:'engine_improvement_requested'});
  assert.equal(requests.length,2);
  const next=requests.at(-1).payload.source_ref;
  const advice=c.store.resolve(next).payload.content.qualification;
  assert.deepEqual(advice.eligible_actions,['source','cc_create','retrieve_evidence']);
  assert.equal(advice.owner_evidence.fresh_native_choices,0);
  assert.equal(advice.owner_evidence.eligible_target_repeats,0);
  assert.equal(advice.owner_evidence.remaining_physical_jobs,1);
  c.store.appendEvent('engine_qualification_evidence_retrieved',{...scope,enrollment:pin,report_sha256,status:'verified'});
  const repeated=await dispatch(c,proposal('retrieve_evidence',next),{authorized:()=>true});
  assert.equal(repeated.status,'optimization_menu_exhausted');
  assert.equal(repeated.done,true);
  assert.match(repeated.reason,/already retained/);
  assert.equal(c.store.events({type:'engine_qualification_reserved'}).length,19);
  assert.equal(c.store.events({type:'engine_improvement_requested'}).length,2);

  await dispatch(c,proposal('source',next),{authorized:()=>true});
  const generic=c.store.events({type:'engine_improvement_requested'}).at(-1).payload.source_ref;
  assert.equal(c.store.resolve(generic).payload.content.qualification.prior_strategy.action,'source');
  const typed1={op:'MUL_MAT',shape:[32,64,1,1]},typed2={op:'MUL_MAT',shape:[64,64,1,1]};
  const first=proposal('source',generic,{source_query:typed1});
  assert.deepEqual(await dispatch(c,first,{authorized:()=>true}),{state:'Same-case investigation queued.'});
  const reply=c.store.events({type:'engine_improvement_requested'}).at(-1).payload.source_ref;
  const second=proposal('source',reply,{source_query:typed2});
  assert.deepEqual(await dispatch(c,second,{authorized:()=>true}),{state:'Same-case investigation queued.'});
  await dispatch(c,first,{authorized:()=>true});
  assert.deepEqual(nativeQueries,[typed1,typed2]);
  assert.equal(c.store.events({type:'rsi_factory_source_query'}).length,2);

  // Reproduce the earlier generic-exhaustion event that skipped this typed
  // request before any capability request. Replay uses its original advice.
  const lostQuery={op:'MUL_MAT',shape:[96,64,1,1]};
  const lost=proposal('source',generic,{source_query:lostQuery});
  c.store.appendEvent('engine_improvement_proposed',lost);
  const genericInput=c.store.resolve(generic).payload.content;
  const lostSource=artifact(c,'rsi_engine_observation',{...genericInput,qualification:{
    ...genericInput.qualification,prior_strategy:lost.proposal.strategy,owner_evidence:{optimization_menu_exhausted:true,
      reason:'The source owner already supplied this same-report discovery evidence.'}}},[generic,lost.ref]);
  const lostKey=digest('legacy mistaken exhaustion');
  c.store.appendEvent('engine_improvement_requested',{...scope,report_sha256,source_ref:lostSource,key:lostKey},
    {id:'qualification-investigation/'+lostKey});
  const latest=proposal('retrieve_evidence',lostSource);
  c.store.appendEvent('engine_improvement_proposed',latest);
  assert.equal(await dispatch.recoverLostSourceQuery(c,latest,{authorized:()=>false}),null);
  assert.deepEqual(await dispatch.recoverLostSourceQuery(c,latest,{authorized:()=>true}),{state:'Same-case investigation queued.'});
  assert.equal(await dispatch.recoverLostSourceQuery(c,latest,{authorized:()=>true}),null);
  assert.deepEqual(nativeQueries,[typed1,typed2,lostQuery]);
  const recovered=c.store.events({type:'engine_improvement_requested'}).at(-1).payload.source_ref;
  assert.equal(c.store.resolve(recovered).refs[1].sha256,lost.ref.sha256);
  assert.equal(c.store.events({type:'engine_improvement_proposed'}).length,2);
  assert.equal(c.store.events({type:'engine_qualification_reserved'}).length,19);
});
