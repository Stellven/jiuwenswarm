// Standard orchestrator handoff for an operator-enrolled, bounded matrix campaign.
import {execFile} from 'node:child_process';
import {createHash, randomUUID} from 'node:crypto';
import {linkSync, mkdirSync, readFileSync, realpathSync, unlinkSync, writeFileSync} from 'node:fs';
import path from 'node:path';
import {artifact} from '../integrations/m2/assess.js';
import {digest} from '../rsi/records/index.js';
import {validQualificationOptimization} from '../rsi/core/controller.js';
import {engineSourceQuery} from './engine-improvement-guide.mjs';
import {dispatchCapabilityStrategy} from './capability-strategy.mjs';
import {fixedControlDecision,fixedControlEnrollment,fixedControlSelection} from './fixed-control.mjs';
import {verifiedSuccessorSeed} from './successor-seed.mjs';
import {confirmationArms,confirmationDecision,confirmationEnrollment,confirmationSelection,
  nativeCounterfactualArm,nativeSearchCounterfactual} from './confirmation-study.mjs';
import {verifyObservedDelivery} from './managed-cockpit.mjs';
import {LabArtifactSource} from './lab-artifact-source.mjs';
import {pendingCaseQA} from './case-thread.mjs';
import {predictionStudyFeedback,studyPredictionAuthor} from './prediction-study-continuation.mjs';
import {factorySelectionBrief,factorySelectionEvidence} from './factory-selection-evidence.mjs';
import {settledEngineMemoryLookup} from './engine-case-memory.mjs';
import {checkSelectorSource,selectorSourceBrief,selectorSourceKey,selectorSourceRequested} from './factory-selector-source.mjs';
import {nativeRetrievalPlaceholderKey,retrieveNativeEvidence} from './native-evidence-retrieval.mjs';
import {freshOptimizationRows,optimizationChoices,optimizationMeasurementActions,standardLabCandidate} from './optimization-choices.mjs';

const read = (c,id) => {
  const record=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  return record ? JSON.parse(record.payload) : null;
};
const events=(c,type,pin)=>c.store.events({type}).map(row=>row.payload).filter(row=>row.factory_id===c.factoryId && row.enrollment===pin);
const hash=bytes=>createHash('sha256').update(bytes).digest('hex');
const allowsScope=(c,route,pin)=>typeof c.allowsStudyScope==='function'
  ? c.allowsStudyScope({id:route.study_id,case_id:route.case_id,enrollment_sha256:pin})
  : !route.study_id;

// Logical boundaries restart in a new enrollment. Physical Factory case waves do not.
export function nextPhysicalWave(c,caseId) {
  let latest=0;
  for (const {payload} of c.store.events({type:'engine_qualification_reserved'})) {
    if (payload.factory_id!==c.factoryId || payload.case_id!==caseId) continue;
    const wave=payload.job?.matrix?.wave;
    if (!Number.isSafeInteger(wave) || wave<1 || (payload.physical_wave!==undefined && payload.physical_wave!==wave))
      throw Error('Retained reservation has an invalid physical wave identity');
    latest=Math.max(latest,wave);
  }
  if (latest===Number.MAX_SAFE_INTEGER) throw Error('Physical wave range exhausted');
  return latest+1;
}

const usedPhysicalSlots=(c,pin)=>new Set(events(c,'engine_qualification_reserved',pin).map(row=>row.job.job_id)).size;

function activeScope(c,route,pin) {
  if (!allowsScope(c,route,pin)) return false;
  if (!route.study_id) return true;
  const scope=c.status().budget?.study_scope;
  if (scope?.id!==route.study_id || scope.case_id!==route.case_id || scope.enrollment_sha256!==pin) return false;
  if (route.performance_phase!=='optimization') return true;
  const budget=c.status().budget;
  const transfer=c.store.events({type:'qualification_study_scope_transferred'}).map(row=>row.payload).findLast(row=>
    row.factory_id===c.factoryId && row.budget_id===budget.id && row.phase==='optimization' &&
    row.successor.enrollment_sha256===pin && row.successor.case_id===route.case_id && row.successor.id===route.study_id);
  return Boolean(transfer?.performance_optimization &&
    transfer.matrix_approval_subject===route.approval_subject &&
    digest(transfer.performance_optimization)===digest(route.performance_optimization));
}

function requirePhysicalAuthority(c,route,pin,authorized) {
  if (typeof c.hasBlockingModelInvocation==='function') c.refresh?.();
  if (!authorized() || !activeScope(c,route,pin)) throw Error('Qualification physical work is outside active study scope');
  if (typeof c.hasBlockingModelInvocation==='function' && c.hasBlockingModelInvocation())
    throw Error('Resolve outstanding model invocation before reserving or dispatching a Lab job');
}

const fixedReferences=2;
const warmupActions=new Set(['predict','profile','retrieve_evidence']);
const studyLimits=['default_waves','search_job_limit','max_lab_jobs','confirmation_jobs'];

function performancePhase(route) {
  return route.performance_phase??'search';
}

function validatePerformanceStudy(route,fixed) {
  const study=route.performance_study, phase=performancePhase(route);
  if (study===undefined && route.performance_phase===undefined && route.performance_native_counterfactual===undefined &&
      route.performance_optimization===undefined) return;
  const optimization=route.performance_optimization;
  if (phase==='optimization' ? !validQualificationOptimization(optimization) || optimization.max_jobs!==route.max_jobs ||
      study?.max_lab_jobs!==16 || study?.search_job_limit!==12 || study?.confirmation_jobs!==4 ||
      route.performance_confirmation!==undefined || route.confirmation_followthrough!==undefined ||
      route.confirmation_amendment!==undefined ||
      !route.optimization_evidence?.baseline?.receipt || route.optimization_evidence.arms?.length!==2 ||
      !route.bindings.length || route.bindings.some(row=>row.subject?.model_sha256!==optimization.model_sha256)
      : optimization!==undefined) throw Error('Invalid same-pack optimization enrollment');
  if (!study || Object.keys(study).length!==studyLimits.length ||
      studyLimits.some(key=>!Number.isSafeInteger(study[key])) ||
      typeof route.study_id!=='string' || !route.study_id.trim() || !Array.isArray(route.allowed_actions) ||
      !['search','confirmation','optimization'].includes(phase) ||
      (route.performance_native_counterfactual!==undefined &&
        (route.performance_native_counterfactual!==true || phase!=='search' || fixed)) ||
      study.default_waves<1 || study.default_waves>study.search_job_limit-fixedReferences ||
      study.search_job_limit>study.max_lab_jobs || study.confirmation_jobs<0 ||
      study.confirmation_jobs>study.max_lab_jobs-study.search_job_limit ||
      route.max_jobs>(phase==='optimization'?optimization.max_jobs:phase==='search'?study.search_job_limit:study.confirmation_jobs) ||
      (fixed && (phase!=='search' || fixed.control.count!==fixedReferences)))
    throw Error('Invalid bounded performance study allocation');
}

export function performanceStudyState(c,route,enrollment) {
  const study=route.performance_study;
  const forStudy=row=>row.factory_id===c.factoryId && row.study_id===route.study_id;
  const enrolled=route.study_id ? c.store.events({type:'engine_qualification_started'})
    .map(row=>row.payload).filter(forStudy) : [];
  if (enrolled.some(row=>row.performance_study && (!study || row.case_id!==route.case_id ||
      digest(row.performance_study)!==digest(study))))
    throw Error('Performance study limits or case differ from the earlier enrollment');
  if (!study) return null;

  const reserved=new Map(c.store.events({type:'engine_qualification_reserved'}).map(row=>row.payload)
    .filter(forStudy).map(row=>[row.job.job_id,row]));
  const released=new Set(c.store.events({type:'engine_qualification_released'}).map(row=>row.payload)
    .filter(row=>row.factory_id===c.factoryId && row.case_id===route.case_id &&
      reserved.has(row.job_id) && reserved.get(row.job_id).enrollment===row.enrollment).map(row=>row.job_id));
  const warmup=[...released].map(id=>reserved.get(id));
  const controls=warmup.filter(row=>row.performance_stage==='reference').length;
  const stock=warmup.filter(row=>row.performance_stage==='stock').length;
  const phase=performancePhase(route);
  const stage=(referenceCount,stockCount)=>referenceCount<fixedReferences ? 'reference'
    : stockCount<study.default_waves ? 'stock' : phase;
  const allowed=step=>step==='reference' || step==='stock'
    ? route.allowed_actions.filter(action=>warmupActions.has(action)) : route.allowed_actions;
  const current=stage(controls,stock);
  const next=stage(controls+Number(current==='reference'),stock+Number(current==='stock'));
  const phaseReservations=[...reserved.values()].filter(row=>(row.performance_phase??'search')===phase);
  const spent=phaseReservations.length;
  const optimizing=phase==='optimization';
  const continuation=optimizing?route.performance_optimization.continuation:null;
  const priorJobs=continuation?.previous_jobs??0;
  if (continuation && enrollment && phaseReservations.filter(row=>row.enrollment!==enrollment).length!==priorJobs)
    throw Error('Optimization continuation does not match the cumulative prior reservations');
  const limit=optimizing?priorJobs+route.performance_optimization.max_jobs:phase==='search'?study.search_job_limit:study.confirmation_jobs;
  const totalLimit=optimizing?study.max_lab_jobs+limit:study.max_lab_jobs;
  return {stage:current,remaining:Math.max(0,Math.min(totalLimit-reserved.size,limit-spent)),
    allowedActions:allowed(current),nextActions:allowed(next)};
}

function requirePerformanceStage(route,fixed,study) {
  if (!study) return;
  const warmup=study.stage==='reference' || study.stage==='stock';
  const methods=route.prediction_context.methods;
  if ((study.stage==='reference' && !fixed) || (warmup && performancePhase(route)!=='search'))
    throw Error('The two fixed references and stock waves must release before this performance phase');
  if (warmup && (methods?.length!==1 || methods[0]!=='stock'))
    throw Error('Performance study warmup requires a Stock-only prediction enrollment');
}

function sealedFile(file, expected) {
  const bytes=readFileSync(file);
  if (expected && hash(bytes)!==expected) throw Error('Changed qualification file '+path.basename(file));
  return {doc:JSON.parse(bytes),sha256:hash(bytes)};
}

// Publish a complete reservation once. A crash before linking leaves only an unused temporary file.
function installReservation(directory,job) {
  mkdirSync(directory,{recursive:true,mode:0o700});
  const file=path.join(directory,job.job_id+'.json'), temp=file+'.'+randomUUID();
  writeFileSync(temp,JSON.stringify(job),{flag:'wx',mode:0o600});
  try { linkSync(temp,file); }
  catch(error) { if (error.code!=='EEXIST') throw error; }
  finally { unlinkSync(temp); }
  if (digest(JSON.parse(readFileSync(file)))!==digest(job)) throw Error('Conflicting Lab reservation');
}

function python(module,args,input,timeout=120000) {
  const bin=process.env.RSI_MANAGED_PYTHON || 'python3';
  return new Promise((resolve,reject)=>{
    const child=execFile(bin,['-B','-m',module,...args],{timeout,maxBuffer:8*1024*1024,windowsHide:true},(error,out,err)=>{
      if(error?.code===1 && module==='jiuwenswarm.factory.matrix_discovery' && input.action==='qualify') {
        try {
          const rejection=JSON.parse(out);
          if (rejection.status==='rejected' && rejection.code==='screen_rejected' && typeof rejection.error==='string' &&
              rejection.error.trim() && rejection.error.length<=512)
            return resolve({status:'rejected',error:rejection.error});
        } catch {}
      }
      if(error) return reject(Error(module+' failed: '+(err.trim()||out.trim()||error.message).slice(-1200)));
      try {resolve(JSON.parse(out));} catch {reject(Error(module+' returned an invalid receipt'));}
    });
    child.stdin.on('error',()=>{});
    child.stdin.end(JSON.stringify(input));
  });
}

export function qualificationRoute(file) {
  const {doc,sha256}=sealedFile(realpathSync(file));
  if (doc.schema!=='rsi.matrix-qualification/1' || !Number.isSafeInteger(doc.max_jobs) || doc.max_jobs<1 ||
      !/^[a-f0-9]{64}$/.test(doc.case_id) || !doc.factory_id || !doc.seed?.request_id ||
      !doc.prediction_context?.expected_policy || !Array.isArray(doc.bindings) || !Array.isArray(doc.runtime_options))
    throw Error('Invalid operator matrix qualification enrollment');
  for (const key of ['worker_root','factory_home','manager_config','factory_task_home'])
    if (!path.isAbsolute(doc[key])) throw Error('Expected an absolute private '+key);
  const fixed=fixedControlEnrollment(doc);
  validatePerformanceStudy(doc,fixed);
  return {route:doc,pin:sha256,fixed,confirmation:confirmationEnrollment(doc)};
}

export function startEngineQualification(c,file,{directory}={}) {
  const {route,pin,fixed,confirmation}=qualificationRoute(file);
  if(c.factoryId!==route.factory_id || !allowsScope(c,route,pin))
    throw Error('Qualification Factory or study scope differs from this controller');
  return c.store.transaction(()=>{
    const id='matrix-qualification-start/'+pin, existing=read(c,id);
    if(existing) return existing;
    const study=performanceStudyState(c,route,pin);
    requirePerformanceStage(route,fixed,study);
    if (confirmation) confirmationArms(c,route,confirmation);
    const successor=route.study_id ? verifiedSuccessorSeed(c,route,pin,directory) : null;
    const seed=successor?.seed??c.store.events({type:'engine_improvement_requested'}).map(row=>row.payload).findLast(row=>
      row.factory_id===c.factoryId && row.case_id===route.case_id && row.request_id===route.seed.request_id &&
      row.report_sha256===route.seed.report_sha256);
    const proof=successor?.proof??c.store.events({type:'managed_wave_verified'}).map(row=>row.payload).find(row=>
      row.factory_id===c.factoryId && row.case_id===route.case_id && row.report_sha256===seed?.report_sha256 &&
      row.request_id===seed?.request_id && /^[a-f0-9]{64}$/.test(row.junit_sha256));
    if(!seed || !proof) throw Error('Qualification requires the retained case, observed report and its UC6 receipt');
    const original=successor?.original??c.store.resolve(seed.source_ref).payload.content;
    if(original.report_sha256!==seed.report_sha256) throw Error('Initial qualification evidence changed');
    const key=digest([pin,seed.key,seed.source_ref]);
    const source_ref=artifact(c,'rsi_engine_observation',{...original,qualification:{
      enrollment:pin,objective:route.objective,eligible_actions:study?.allowedActions??route.allowed_actions,
      verified_report:route.seed.report_sha256,previous_uc6:proof.junit_sha256,
      remaining_jobs:Math.min(route.max_jobs,study?.remaining??route.max_jobs),
      ...(successor && {successor_release:successor.successor_release,
        ...(original.qualification?.analysis && {analysis:original.qualification.analysis})}),
      ...(route.performance_optimization && {optimization_evidence:route.optimization_evidence}),
      ...(fixed && {fixed_control:{count:fixed.control.count,choices:fixed.control.choices,
        source_report_sha256:fixed.control.source_report_sha256}})
    }},[seed.source_ref,proof.proposal_ref]);
    const request={...seed,key,source_ref,at:new Date(c.now()).toISOString(),symptom:route.objective};
    delete request.experiment;
    if (successor) {
      delete request.evidence_key;
      delete request.retry_adapter_sha256;
    }
    c.store.appendEvent('engine_improvement_requested',request,{id:'matrix-qualification-request/'+key});
    const data={factory_id:c.factoryId,case_id:route.case_id,enrollment:pin,key,source_ref,seed:route.seed,
      ...(route.study_id && {study_id:route.study_id}),
      ...(study && {performance_study:route.performance_study,performance_phase:performancePhase(route)}),
      ...(route.performance_optimization && {performance_optimization:route.performance_optimization}),
      ...(successor && {prediction_policy:{policy:route.prediction_context.expected_policy,
        ...(route.prediction_context.methods && {methods:route.prediction_context.methods}),
        ...(route.prediction_context.incumbent_method && {incumbent_method:route.prediction_context.incumbent_method}),
        ...(route.prediction_context.generated_candidate && {candidate_revision:route.prediction_context.generated_candidate.revision})}})};
    c.store.appendEvent('engine_qualification_started',data,{id});
    return data;
  });
}

function matchesEnrollment(c,pin,sourceRef,qualification) {
  if (!qualification || !sourceRef?.sha256) return false;
  if (qualification.enrollment) return qualification.enrollment===pin;
  // Runs created before the source record carried the enrollment still have a sealed start or reservation.
  const start=read(c,'matrix-qualification-start/'+pin);
  if (start?.source_ref?.sha256===sourceRef.sha256) return true;
  return Boolean(qualification.selection?.sha256 && events(c,'engine_qualification_reserved',pin).some(row=>
    row.case_id===start?.case_id && row.number===qualification.wave && row.selection_ref.sha256===qualification.selection.sha256));
}

function correctionEngineMemory(c,request,correction) {
  const rows=c.store.db.prepare("SELECT payload FROM events WHERE type='orchestration_diagnosis_lookup' "+
    "AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.case_id')=? "+
    "AND json_extract(payload,'$.key')=? ORDER BY seq DESC").all(c.factoryId,request.case_id,correction.original_key);
  for (const row of rows) {
    const {ref}=JSON.parse(row.payload);
    const recovered=settledEngineMemoryLookup(c,{...request,strategy_correction:correction},c.store.resolve(ref));
    if (recovered && (recovered.data.physical_count || recovered.data.attempts.length))
      return artifact(c,'rsi_engine_case_memory',recovered.data,[ref,...recovered.refs],'orchestrator');
  }
  return null;
}

export function qualificationRecoveryRevision() {
  const modules=['../integrations/diagnosis/deepagent_worker.py','../integrations/diagnosis/deepagent.mjs',
    '../integrations/diagnosis/provider_transport.py','../integrations/diagnosis/pc-subscription.mjs',
    '../integrations/m2/subscription.js','./orchestrator.mjs','./engine-improvement-guide.mjs','./routine-diagnosis-budget.mjs',
    './capability-strategy.mjs','../../../jiuwenswarm/factory/engine_source_cycle.py',
    '../../../jiuwenswarm/factory/engine_source_discovery.py',
    '../../../jiuwenswarm/factory/deep_agent_runtime.py','../../../jiuwenswarm/server/runtime/codex_subscription/factory_api.py'];
  return digest([process.env.RSI_DIAGNOSIS_MODEL??null,process.env.RSI_DIAGNOSIS_PC_URL??null,
    ...modules.map(name=>digest(readFileSync(new URL(name,import.meta.url))))]);
}

function hasStructuredObservationAttempt(rejection) {
  try {
    const reply=JSON.parse(rejection?.payload.content.reply);
    return reply && typeof reply==='object' && !Array.isArray(reply) &&
      reply.abstain!==true && reply.action!=='abstain' && reply.strategy?.action!=='abstain' &&
      ['observation_pointer','change','evaluation','strategy'].some(key=>Object.hasOwn(reply,key));
  } catch {
    return false;
  }
}

export function recoverSettledInvestigation(c,route,revision,pin,{schemaOnly=false}={}) {
  if (!allowsScope(c,route,pin)) return;
  return c.store.transaction(()=>{
    c.refresh();
    if (c.hasBlockingModelInvocation() || !activeScope(c,route,pin)) return;
    const requests=c.store.events({type:'engine_improvement_requested'}).map(event=>event.payload).filter(row=>
      row.factory_id===c.factoryId && row.case_id===route.case_id);
    const latest=requests.at(-1);
    const existingCorrection=latest?.strategy_correction ? latest : null;
    if (existingCorrection && c.refresh().modelInvocations?.['diagnosis/'+existingCorrection.key]) return;
    const request=existingCorrection
      ? requests.findLast(row=>row.key===existingCorrection.strategy_correction.original_key &&
          row.report_sha256===existingCorrection.report_sha256) : latest;
    if (!request || request.retry_adapter_sha256===revision || request.strategy_correction) return;
    const evidence=c.store.resolve(request.source_ref).payload.content;
    if (!matchesEnrollment(c,pin,request.source_ref,evidence.qualification)) return;
    const key='diagnosis/'+request.key, call=c.refresh().modelInvocations?.[key];
    if (call?.status!=='invalid') return;
    const receipt=c.store.events({type:'model_invocation_receipt'}).map(e=>e.payload).findLast(r=>r.key===key);
    if (!receipt?.usage) return;
    const recorded=type=>c.store.events({type}).map(e=>e.payload).filter(r=>r.key===key &&
      r.factory_id===c.factoryId && r.case_id===route.case_id);
    const intents=recorded('diagnosis_provider_intent'),confirmed=recorded('diagnosis_provider_receipt');
    const fields=['input_tokens','cached_input_tokens','output_tokens'];
    const sameWire=(i,r)=>i.wire_id===r.wire_id && i.role===r.role && i.index===r.index;
    if (intents.length) {
      if (intents.length!==confirmed.length || intents.some(i=>confirmed.filter(r=>sameWire(i,r)).length!==1) ||
          fields.some(f=>confirmed.some(r=>!Number.isSafeInteger(r.usage?.[f]) || r.usage[f]<0) ||
            confirmed.reduce((total,r)=>total+r.usage[f],0)!==receipt.usage[f])) return;
    } else {
      const usage=recorded('diagnosis_provider_usage').at(-1);
      if (confirmed.length || !Array.isArray(usage?.calls) || usage.calls.length || fields.some(f=>receipt.usage[f]!==0)) return;
    }
    const rejection=c.store.events({type:'orchestration_invalid'}).map(event=>event.payload).findLast(row=>
      row.factory_id===c.factoryId && row.key===request.key && (!row.case_id || row.case_id===route.case_id));
    const schemaRejected=intents.length && receipt.usage.input_tokens>0 &&
      ['invalid-strategy','invalid-format','invalid-observation','invalid-assessment','invalid-axes'].includes(rejection?.reason);
    if (schemaOnly && !schemaRejected) return;
    let correction;
    if (schemaRejected) {
      const rejected=rejection.rejected_reply_ref?c.store.resolve(rejection.rejected_reply_ref):null;
      if (rejected && (rejected.factory_id!==c.factoryId || rejected.visibility!=='restricted' ||
          rejected.payload.artifact_type!=='rsi_engine_proposal_rejection' || rejected.payload.content.key!==key ||
          rejected.payload.content.case_id!==route.case_id)) throw Error('Schema rejection custody mismatch');
      if (schemaOnly && !hasStructuredObservationAttempt(rejected)) return;
      correction={original_key:request.key,reason:rejection.reason,
        original_reply:rejected?'retained privately':'unavailable for this attempt',
        issues:rejected?.payload.content.issues??[]};
    }
    const id='engine-attempt-retried/'+request.key;
    const settled=read(c,id);
    if (existingCorrection) {
      const supplement='engine-correction-memory/'+existingCorrection.key;
      if (!correction || settled?.retry_key!==existingCorrection.key || existingCorrection.strategy_correction.engine_memory_ref ||
          read(c,supplement) || read(c,'orchestration-skip/'+existingCorrection.key)) return;
      const ref=correctionEngineMemory(c,request,correction);
      if (ref) c.store.appendEvent('engine_qualification_correction_memory',{factory_id:c.factoryId,case_id:request.case_id,
        enrollment:pin,report_sha256:request.report_sha256,original_key:request.key,correction_key:existingCorrection.key,
        engine_memory_ref:ref},{id:supplement});
      return;
    }
    if (settled) return;
    if (correction) {
      const ref=correctionEngineMemory(c,request,correction);
      if (ref) correction.engine_memory_ref=ref;
    }
    const next=digest([request.key,revision]);
    c.store.appendEvent('engine_investigation_retried',{factory_id:c.factoryId,case_id:request.case_id,
      original_key:request.key,retry_key:next,adapter_sha256:revision,reason:correction?'One schema correction after exact usage settlement.':
        intents.length?'Every provider invocation was settled.':'Verified provider did not start.',
      ...(rejection?.rejected_reply_ref && {rejected_reply_ref:rejection.rejected_reply_ref})},{id});
    const retry={...request,key:next,retry_adapter_sha256:revision,at:new Date(c.now()).toISOString(),
      ...(correction && {strategy_correction:correction})};
    delete retry.evidence_key;
    c.store.appendEvent('engine_improvement_requested',retry,{id:'engine-attempt/'+next});
  });
}

function scopeMeasurement(route,job,result,fixed) {
  const d=result.managed, report=JSON.parse(result.report_json);
  if (digest(result.request)!==digest(job) || digest(result.report_json)!==result.report_sha256 ||
      d?.job_id!==job.job_id || d.task_id!=='engine-wave-'+job.job_id || d.engine_id!==job.subject.executable_sha256 ||
      d.factory_home!==route.factory_home || result.build?.head_tree!==job.subject.head_tree ||
      result.build.build_key!==job.subject.build_key || result.build.executable_sha256!==d.engine_id ||
      report.model_sha256!==job.subject.model_sha256 || report.workloads_sha256!==route.workloads_sha256 ||
      report.reference_sha256!==route.bindings.find(b=>b.config_sha256===job.config_sha256)?.reference_sha256 ||
      !Number.isFinite(report.tok_s) || report.tok_s<=0 || typeof report.stable!=='boolean' ||
      typeof report.parity!=='boolean' || !Object.keys(report.parity_by_workload??{}).length ||
      report.parity!==Object.values(report.parity_by_workload).every(v=>v===true))
    throw Error('Official Lab result and frozen Scheduler subject differ');
  if (fixed && (report.timing!=='client_stream' || report.gpu_uuid!==fixed.gpu_uuid ||
      !Number.isFinite(report.first_seen?.tok_s) || report.first_seen.tok_s<=0 ||
      Object.keys(report.first_seen.parity_by_workload??{}).sort().join()!==
        Object.keys(report.parity_by_workload).sort().join()))
    throw Error('Fixed control omitted its separate first-seen measurement or used another GPU');
  return {delivery:d,speed:report.tok_s,parity:report.parity && report.stable,
    ...(fixed && {first_seen_tok_s:report.first_seen.tok_s})};
}

function nextInput(route,pin,number,released,proposal) {
  const explored=released.filter(row=>!row.fixed_control && !row.confirmation);
  const boundary=number-(released.length-explored.filter(row=>!row.native_counterfactual).length);
  if (boundary<1) throw Error('The enrolled fixed-control measurements precede native exploration');
  const context={...route.prediction_context,case_id:route.case_id,boundary_number:boundary,
    history:[...route.prediction_context.history,...explored.map(row=>row.observation)]};
  const selection={...route.selection,wave_id:route.prediction_context.campaign_id+'-wave-'+boundary};
  return {action:'dispatch',prediction_context:context,selection,
    factory:{home:route.factory_task_home,task_id:'matrix-'+digest([pin,number,proposal.ref]).slice(0,24),node_id:'combine_cdr'}};
}

async function reserve(c,route,pin,number,released,proposal,authorized,profiles,fixed,retrieval,confirmation,comparison) {
  requirePhysicalAuthority(c,route,pin,authorized);
  const key='matrix-wave/'+digest([pin,number]);
  const existing=read(c,key);
  if (existing) return existing;
  const study=performanceStudyState(c,route,pin);
  if (study?.remaining===0 || usedPhysicalSlots(c,pin)>=route.max_jobs)
    throw Error('The qualification has no remaining Lab reservations for this phase');
  if (study && ((study.stage==='reference')!==Boolean(fixed) ||
      (study.stage==='confirmation')!==Boolean(confirmation && study.stage!=='optimization') ||
      (study.stage==='optimization' && confirmation && confirmation.arm!=='optimization-repeat')))
    throw Error('The next qualification wave differs from the performance study phase');

  let selection, choices, candidate, binding, runtime, decisionDigest, comparisonDigest, nativeIds;
  let controlProof, confirmationProof, nativeProof, pendingComparison;
  const repeat=fixed??confirmation??comparison;
  if (repeat) {
    const mode=fixed?'fixed-control':confirmation?'confirmation':'native-counterfactual';
    const waveId=route.prediction_context.campaign_id+'-'+mode+'-'+number;
    const request={action:'dispatch',selection:fixed ? fixedControlSelection(route,fixed,waveId)
      : confirmationSelection(route,repeat,waveId),
      factory:{home:route.factory_task_home,task_id:mode+'-'+digest([pin,number]).slice(0,24),node_id:'combine_cdr'}};
    if (profiles && !profiles.includes(repeat.binding.config_sha256))
      throw Error('Repeated measurement lacks the requested instrumentation');
    selection=await python('jiuwenswarm.factory.matrix_prediction',[],request);
    if (fixed) {
      controlProof=fixedControlDecision(fixed,{selection:request.selection,native:selection,number,
        enrollment:pin,taskId:request.factory.task_id});
      selection={...selection,fixed_control:controlProof,control_input:request};
    } else {
      const proof=confirmationDecision(repeat,selection,{enrollment:pin,number,waveId,taskId:request.factory.task_id});
      if (comparison) {
        nativeProof=proof;
        selection={...selection,native_counterfactual:proof,counterfactual_input:request};
      } else {
        confirmationProof=proof;
        selection={...selection,confirmation:proof,confirmation_input:request};
      }
    }
    ({candidate,binding}=repeat);
    choices=fixed ? fixed.control.choices : repeat.choices;
    runtime={recipe:repeat.recipe};
    decisionDigest=(controlProof??confirmationProof??nativeProof).decision_sha256;
    comparisonDigest=repeat.comparison_digest;
  } else {
    const input=nextInput(route,pin,number,released,proposal);
    selection=await python('jiuwenswarm.factory.matrix_prediction',[],input);
    const report=selection.cdr_report, decision=report?.prediction;
    if (!selection.verification?.done || !decision?.decision_digest || !decision.boundary?.menu)
      throw Error('Missing verified native Factory matrix decision');
    if (study?.stage==='stock' && (decision.strategy?.policy?.method!=='stock' ||
        decision.strategy.ranking_objective!=='native'))
      throw Error('Performance study warmup did not use the approved native Stock policy');
    const selected=report.matrix.filter(row=>decision.boundary.menu.some(m=>!m.anchor && m.candidate.id===row.prediction_candidate?.id));
    if (selected.length!==1) throw Error('Sequential qualification requires exactly one new native selection');
    ({prediction_candidate:candidate,choices}=selected[0]);
    if (input.prediction_context.history.some(obs=>obs.candidate.id===candidate.id))
      throw Error('Native selector returned an already observed candidate');
    const bindings=route.bindings.filter(entry=>Object.entries(entry.choices).every(([key,value])=>choices[key]===value));
    runtime=route.runtime_options.find(option=>option.name===choices[route.runtime_slot]);
    if (bindings.length!==1 || !runtime) throw Error('No unambiguous physical binding for the selected matrix row');
    [binding]=bindings;
    decisionDigest=decision.decision_digest;
    comparisonDigest=decision.boundary.comparison_digest;
    nativeIds=decision.boundary.native_selected_ids;
    if (study?.stage==='search' && study.remaining>=2 && number<route.max_jobs)
      pendingComparison=nativeSearchCounterfactual(route,decision,candidate.id);
  }
  if (profiles && !profiles.includes(binding.config_sha256)) throw Error('Selected configuration lacks the requested instrumentation');
  const packet={schema:'rsi.engine-experiment/3',case_id:route.case_id,factory_id:route.factory_id,
    proposal_sha256:proposal.ref.sha256,parent_report_sha256:proposal.report_sha256,config_sha256:binding.config_sha256,
    recipe:runtime.recipe,subject:binding.subject,matrix:{decision_sha256:decisionDigest,
      candidate_id:candidate.id,candidate_sha256:candidate.digest,choices}};
  return c.store.transaction(()=>{
    requirePhysicalAuthority(c,route,pin,authorized);
    const prior=read(c,key);
    if (prior) {
      const bound={...packet,matrix:{...packet.matrix,wave:prior.job.matrix.wave}};
      if (prior.job.job_id!==digest(bound)) throw Error('Conflicting selection at frozen wave boundary');
      return prior;
    }
    const current=performanceStudyState(c,route,pin), used=usedPhysicalSlots(c,pin);
    if (current?.remaining===0 || used>=route.max_jobs || current?.stage!==study?.stage)
      throw Error('Performance study allocation changed before reservation');
    const physical_wave=nextPhysicalWave(c,route.case_id);
    const bound={...packet,matrix:{...packet.matrix,wave:physical_wave}};
    const job={...bound,job_id:digest(bound)};
    const firstComparison=pendingComparison && !c.store.events({type:'engine_qualification_reserved'}).some(({payload})=>
      payload.factory_id===c.factoryId && payload.study_id===route.study_id && payload.pending_native_counterfactual);
    const selection_ref=artifact(c,'rsi_matrix_selection',selection,
      [proposal.ref,...(retrieval?[retrieval.result_ref]:[])]);
    const record={factory_id:c.factoryId,case_id:route.case_id,enrollment:pin,number,physical_wave,job,candidate,
      proposal_ref:proposal.ref,selection_ref,comparison_digest:comparisonDigest,
      factory_home:route.factory_home,objective:route.objective,
      allowed_actions:firstComparison ? route.allowed_actions.filter(action=>warmupActions.has(action))
        : current?.nextActions??route.allowed_actions,
      remaining_jobs:Math.min(route.max_jobs-used-1,current ? current.remaining-1 : route.max_jobs-used-1),
      ...(route.study_id && {study_id:route.study_id}),
      ...(current && {performance_phase:performancePhase(route),performance_stage:current.stage}),
      ...(controlProof && {fixed_control:controlProof,dispatch_authority:'operator_fixed_control'}),
      ...(confirmationProof && {confirmation:confirmationProof,dispatch_authority:'operator_matched_confirmation'}),
      ...(nativeIds && {native_selected_ids:nativeIds}),
      ...(firstComparison && {pending_native_counterfactual:pendingComparison}),
      ...(nativeProof && {native_counterfactual:nativeProof,dispatch_authority:'operator_same_menu_native_comparison'}),
      ...(retrieval && {requested_action:'retrieve_evidence',native_retrieval_ref:retrieval.result_ref}),
      at:new Date(c.now()).toISOString()};
    c.store.appendEvent('engine_qualification_reserved',record,{id:key});
    c.store.appendEvent('engine_matrix_reservation',{factory_id:c.factoryId,key},{id:'matrix-lab-job/'+job.job_id});
    return record;
  });
}

async function release(c,route,pin,reservation,delivery,proposal,directory,config) {
  const {job}=reservation;
  const id='matrix-release/'+job.job_id, previous=read(c,id);
  if (previous) return previous;
  const verified=await verifyObservedDelivery({controller:c,config,directory,factory_home:route.factory_home,
    lab_url:route.manager_url,request_id:delivery.delivery.request_id,report_sha256:delivery.delivery.report_sha256,
    case_id:route.case_id,proposal:proposal.ref,not_before:reservation.at});
  return c.store.transaction(()=>{
    const already=read(c,id);
    if (already) return already;
    const observation={candidate:reservation.candidate,status:'measured',receipt_digest:delivery.delivery.report_sha256,
      speed:delivery.speed,parity:delivery.parity,comparison_digest:reservation.comparison_digest};
    const result={factory_id:c.factoryId,case_id:route.case_id,enrollment:pin,number:reservation.number,
      job_id:job.job_id,request_id:delivery.delivery.request_id,observation,proposal_ref:proposal.ref,
      selection_ref:reservation.selection_ref,uc6:verified,
      ...(reservation.physical_wave!==undefined && {physical_wave:reservation.physical_wave}),
      ...(reservation.fixed_control && {fixed_control:reservation.fixed_control,first_seen_tok_s:delivery.first_seen_tok_s}),
      ...(reservation.native_counterfactual && {native_counterfactual:reservation.native_counterfactual}),
      ...(reservation.confirmation && {confirmation:reservation.confirmation,
        ...(delivery.first_seen_tok_s!==undefined && {first_seen_tok_s:delivery.first_seen_tok_s})})};
    c.store.appendEvent('engine_qualification_released',result,{id});
    return result;
  });
}

function continueInvestigation(c,proposal,outcome,authorized) {
  const key=outcome.investigation_key??digest([proposal.case_id,proposal.ref,outcome.result_ref??outcome.action]);
  return c.store.transaction(()=>{
    const id='qualification-investigation/'+key;
    if (read(c,id)) return {state:'Same-case investigation queued.'};
    if (!authorized()) throw Error('Investigation authorization changed');
    const prior=c.store.events({type:'engine_improvement_requested'}).map(row=>row.payload).findLast(row=>
      row.case_id===proposal.case_id && row.source_ref.sha256===proposal.evidence_ref.sha256);
    if (!prior) throw Error('Missing original request for investigation');
    const evidence=c.store.resolve(prior.source_ref).payload.content;
    const refs=[prior.source_ref,proposal.ref,...(outcome.result_ref?[outcome.result_ref]:[]),
      ...(outcome.owner_ref?[outcome.owner_ref]:[])];
    const qualification={...evidence.qualification,
      ...(outcome.eligible_actions && {eligible_actions:outcome.eligible_actions}),
      prior_strategy:proposal.proposal.strategy,owner_evidence:outcome.continuation??null};
    if (outcome.decision_ready) delete qualification.open_question;
    else qualification.open_question=outcome.question??proposal.proposal.strategy.validation;
    const source_ref=artifact(c,'rsi_engine_observation',{...evidence,qualification,
      evidence_refs:[...(evidence.evidence_refs??[]),...refs.slice(1)]},refs);
    const request={...prior,key,source_ref,symptom:outcome.decision_ready
      ? outcome.symptom??'Choose the next eligible strategy using the retained prediction screening and measured report.'
      : 'Resolve the outstanding investigation using the enrolled case readers and owner evidence',
      at:new Date(c.now()).toISOString()};
    delete request.evidence_key;
    c.store.appendEvent('engine_improvement_requested',request,{id});
    return {state:'Same-case investigation queued.'};
  });
}

function sourceQueryRecovery(c,route,pin,proposal,observation,allowedActions,authorized) {
  const {strategy}=proposal.proposal;
  if (strategy.action!=='retrieve_evidence' || !allowedActions.includes('source') ||
      !route.capabilities?.source?.autonomous) return null;
  const latestQA=c.store.events({type:'case_qa_wait'}).map(row=>row.payload).findLast(row=>
    row.factory_id===c.factoryId && row.case_id===route.case_id && row.report_sha256===proposal.report_sha256 &&
    read(c,'case-qa-reply/'+row.key));
  const words=[strategy.inquiry?.question,strategy.rationale,strategy.validation,
    observation.qualification.open_question,latestQA?.question].filter(Boolean);
  const asksSource=words.find(text=>/\b(?:source|implementation)\b/i.test(text) &&
    /\b(?:CUDA|kernel|dispatch|operation|shape)\b/i.test(text) &&
    /\b(?:pinned|tracked|static|local|exact|checkout|repository)\b/i.test(text));
  if (!asksSource) return null;
  const key=digest(['cuda-source-query-available/1',c.factoryId,route.case_id,pin,proposal.report_sha256]);
  const queued=read(c,'qualification-investigation/'+key);
  if (queued) {
    const source=c.store.resolve(queued.source_ref);
    return source.refs[1]?.sha256===proposal.ref.sha256 && !c.status().modelInvocations?.['diagnosis/'+key]?
      {state:'Same-case source inquiry decision queued.'}:null;
  }
  return continueInvestigation(c,proposal,{investigation_key:key,decision_ready:true,eligible_actions:allowedActions,
    continuation:{schema:'rsi.factory-source-query-available/1',status:'available',report_sha256:proposal.report_sha256,
      previous_question:asksSource.slice(0,1024),
      guidance:'The enrolled source owner can now inspect the pinned tree for the exact CUDA operation and four-axis shape observed on this report. Select source with source_query to ask it. Source inspection grants no edit or activation.'},
    symptom:'Consider the authenticated same-report source reader for the outstanding named source question.'},authorized);
}

function legacyRetrieval(c,proposal) {
  return read(c,'qualification-investigation/'+nativeRetrievalPlaceholderKey(proposal));
}

function sameReportQAComplete(c,scope) {
  if (pendingCaseQA(c).some(wait=>wait.case_id===scope.case_id)) return false;
  return c.store.events({type:'case_qa_wait'}).map(row=>row.payload)
    .filter(wait=>wait.factory_id===c.factoryId && wait.case_id===scope.case_id && wait.report_sha256===scope.report_sha256)
    .every(wait=>{
      const reply=read(c,'case-qa-reply/'+wait.key);
      if (reply?.case_id!==scope.case_id || !reply.ref) return false;
      const evidence=c.store.resolve(reply.ref).payload.content;
      return evidence.case_id===scope.case_id && evidence.report_sha256===scope.report_sha256;
    });
}

async function retainNativeRetrieval(c,pin,proposal,previous,source,authorized) {
  const scope={case_id:proposal.case_id,report_sha256:proposal.report_sha256,request_id:previous.request_id,
    package_id:previous.package_id,release_digest:previous.release_digest,engine_id:previous.engine_id};
  const selection=factorySelectionEvidence(c,{...scope,task_id:previous.task_id,qualification:previous.qualification});
  const selectionPin=previous.qualification.selection?.sha256??null;
  const priorKey=digest([c.factoryId,pin,scope,selectionPin]);
  const key=selection?digest([priorKey,'factory-selection-evidence/1']):priorKey;
  const id='qualification-native-evidence/'+key;
  if (!sameReportQAComplete(c,scope))
    return {state:'Native evidence retrieval awaits same-report QA completion.',status:'pending'};
  const labEvidence=await retrieveNativeEvidence(source,scope);
  if (labEvidence.status!=='verified') return {state:labEvidence.reason,status:labEvidence.status};
  const evidence=selection?{...labEvidence,factory_selection:factorySelectionBrief(selection)}:labEvidence;
  return c.store.transaction(()=>{
    if (!authorized() || !sameReportQAComplete(c,scope)) throw Error('Native evidence retrieval authority changed');
    let retained=read(c,id);
    if (retained && digest(retained.continuation)!==digest(evidence))
      throw Error('Verified native evidence differs from the retained case retrieval');
    if (!retained) {
      const result_ref=artifact(c,'rsi_native_evidence_retrieval',evidence,
        [proposal.evidence_ref,proposal.ref,...(selection?[selection.selection_ref,selection.measurement_ref]:[])],'orchestrator');
      retained={factory_id:c.factoryId,case_id:scope.case_id,enrollment:pin,report_sha256:scope.report_sha256,
        status:'verified',result_ref,continuation:evidence,investigation_key:digest(['native-evidence-continuation',key])};
      c.store.appendEvent('engine_qualification_evidence_retrieved',{...retained},{id});
    }
    const legacy=legacyRetrieval(c,proposal);
    if (legacy && !read(c,'orchestration-skip/'+legacy.key))
      c.store.appendEvent('orchestration_skip',{factory_id:c.factoryId,case_id:scope.case_id,key:legacy.key,
        reason:'Replaced the unfulfilled placeholder with verified native evidence.',ref:retained.result_ref},
      {id:'orchestration-skip/'+legacy.key});
    return retained;
  });
}


async function retainSelectorSource(c,route,pin,proposal,previous,authorized,selectorRead,pending) {
  if (!route.study_id || !activeScope(c,route,pin) || !selectorSourceRequested(proposal.proposal)) return null;
  const scope={case_id:proposal.case_id,report_sha256:proposal.report_sha256,request_id:previous.request_id,
    task_id:previous.task_id,package_id:previous.package_id,release_digest:previous.release_digest,
    qualification:previous.qualification};
  const selection=factorySelectionEvidence(c,scope);
  if (!selection?.ranking_diagnostics || selection.source_enrollment!==pin)
    return {status:'pending',state:'No released selector decision under the exact active policy.'};
  const release=read(c,'matrix-release/'+selection.job_id);
  if (release?.observation?.receipt_digest!==scope.report_sha256 || release.uc6?.result!=='passed' ||
      !sameReportQAComplete(c,scope))
    return {status:'pending',state:'Selector source retrieval awaits exact native release and same-report QA.'};
  const key=selectorSourceKey(c.factoryId,pin,scope.case_id,scope.report_sha256,selection.selection_ref,selection.decision_sha256);
  const id='qualification-selector-source/'+key;
  if (read(c,id)) return {status:'available',state:'Verified selector source is already attached to this case decision.'};
  const result=await selectorRead({context:route.prediction_context,approval_subject:route.approval_subject,
    boundary:selection.boundary_number,case_id:scope.case_id,decision_sha256:selection.decision_sha256});
  if (result.status==='unavailable') return {status:'pending',state:result.reason};
  checkSelectorSource(result,selection,route);
  return c.store.transaction(()=>{
    if (!authorized() || !activeScope(c,route,pin) || !sameReportQAComplete(c,scope))
      throw Error('Selector source evidence authority changed');
    if (read(c,id)) return {status:'available',state:'Verified selector source is already attached to this case decision.'};
    const result_ref=artifact(c,'rsi_factory_selector_source',{...result,report_sha256:scope.report_sha256,
      selection_ref:selection.selection_ref},[selection.selection_ref,selection.measurement_ref,proposal.ref],'orchestrator');
    const continuation=selectorSourceBrief(result,selection,result_ref);
    const outcome=continueInvestigation(c,proposal,{investigation_key:key,result_ref,continuation,decision_ready:true,
      symptom:'Use the verified Factory ranking predicate and replay arithmetic with the measured report. Choose the next eligible acquisition.'},authorized);
    c.store.appendEvent('engine_qualification_selector_source_retrieved',{factory_id:c.factoryId,case_id:scope.case_id,
      enrollment:pin,report_sha256:scope.report_sha256,decision_sha256:selection.decision_sha256,result_ref},{id});
    // Only supersede an older pending retrieval for this same report and native selection.
    for (const request of pending) {
      if (request.case_id!==scope.case_id || request.report_sha256!==scope.report_sha256) continue;
      const evidence=c.store.resolve(request.source_ref).payload.content;
      const prior=evidence.qualification;
      if (prior?.enrollment!==pin || prior?.prior_strategy?.action!=='retrieve_evidence' ||
          prior.selection?.sha256!==selection.selection_ref.sha256 || request.key===key ||
          !read(c,'qualification-investigation/'+request.key) || read(c,'orchestration-skip/'+request.key)) continue;
      c.store.appendEvent('orchestration_skip',{factory_id:c.factoryId,case_id:scope.case_id,key:request.key,
        reason:'Verified Factory selector source fulfilled the prior same-decision evidence request.',ref:result_ref},
      {id:'orchestration-skip/'+request.key});
    }
    return {...outcome,status:'verified',evidenceAdded:true,result_ref};
  });
}

export function retainQualificationFailure(c,route,reservation,result) {
  if (result.status==='unavailable') return null;
  const failure=result.failure, {job}=reservation;
  if (result.status!=='verified_terminal_failure' || failure?.job_id!==job.job_id ||
      failure.request_sha256!==digest(job) || failure.case_id!==route.case_id ||
      failure.factory_id!==c.factoryId || failure.task_id!=='engine-wave-'+job.job_id ||
      !failure.request_id || !failure.terminal_message_id || !failure.release_digest ||
      typeof failure.retryable!=='boolean' || (failure.retryable &&
        (failure.classification!=='scheduler_wave_collision' || failure.state!=='failed' ||
         failure.proof?.wave!==job.matrix.wave)))
    throw Error('Lab terminal failure does not bind the exact reserved job');
  return c.store.transaction(()=>{
    const id='matrix-failed/'+job.job_id, prior=read(c,id);
    if (prior) {
      if (digest(c.store.resolve(prior.failure_ref).payload.content)!==digest(failure))
        throw Error('Conflicting terminal Lab failure');
      return prior;
    }
    if (read(c,'matrix-delivered/'+job.job_id)) throw Error('Job already has a verified measurement delivery');
    const failure_ref=artifact(c,'rsi_engine_experiment_failure',failure,[reservation.selection_ref]);
    const record={factory_id:c.factoryId,case_id:route.case_id,enrollment:reservation.enrollment,
      ...(reservation.study_id && {study_id:reservation.study_id}),number:reservation.number,
      physical_wave:job.matrix.wave,job_id:job.job_id,request_id:failure.request_id,
      failure_ref,state:failure.state,retryable:failure.retryable};
    c.store.appendEvent('engine_qualification_failed',record,{id});
    return record;
  });
}

export function reserveCollisionRetry(c,route,pin,failed,terminal,authorized) {
  return c.store.transaction(()=>{
    requirePhysicalAuthority(c,route,pin,authorized);
    const original=read(c,'matrix-failed/'+failed.job.job_id);
    const artifact=c.store.resolve(terminal.failure_ref);
    const {content:proof,artifact_type}=artifact.payload;
    if (!original || digest(original)!==digest(terminal) || terminal.enrollment!==pin ||
        terminal.case_id!==route.case_id || terminal.factory_id!==c.factoryId ||
        failed.enrollment!==pin || failed.retry_of || !terminal.retryable ||
        artifact.factory_id!==c.factoryId || !artifact.refs.some(ref=>digest(ref)===digest(failed.selection_ref)) ||
        artifact_type!=='rsi_engine_experiment_failure' || proof.retryable!==true ||
        proof.classification!=='scheduler_wave_collision' || proof.job_id!==failed.job.job_id ||
        proof.request_sha256!==digest(failed.job) || proof.proof?.wave!==failed.job.matrix.wave)
      return null;
    const key='matrix-wave-retry/'+failed.job.job_id, prior=read(c,key);
    if (prior) return prior;
    const used=usedPhysicalSlots(c,pin), study=performanceStudyState(c,route,pin);
    if (used>=route.max_jobs || study?.remaining===0) return null;
    const physical_wave=nextPhysicalWave(c,route.case_id);
    const packet={...failed.job,matrix:{...failed.job.matrix,wave:physical_wave}};
    delete packet.job_id;
    const job={...packet,job_id:digest(packet)};
    const record={...failed,job,physical_wave,retry_of:failed.job.job_id,
      failed_attempt_ref:terminal.failure_ref,
      remaining_jobs:Math.min(route.max_jobs-used-1,study ? study.remaining-1 : route.max_jobs-used-1),
      at:new Date(c.now()).toISOString()};
    c.store.appendEvent('engine_qualification_reserved',record,{id:key});
    c.store.appendEvent('engine_matrix_reservation',{factory_id:c.factoryId,key},{id:'matrix-lab-job/'+job.job_id});
    return record;
  });
}

function optimizationRepeat(c,route,pin,released) {
  if (route.performance_phase!=='optimization' || route.performance_optimization.continuation) return null;
  const reservations=events(c,'engine_qualification_reserved',pin);
  const repeated=new Set(reservations.map(row=>row.confirmation?.source_job_id).filter(Boolean));
  const choices=released.filter(row=>row.observation.parity && row.observation.speed>=1000 &&
    row.uc6?.result==='passed' && !row.confirmation && !repeated.has(row.job_id))
    .sort((a,b)=>b.observation.speed-a.observation.speed || a.number-b.number);
  const original=choices[0];
  if (!original) return null;
  const source=reservations.find(row=>row.job.job_id===original.job_id);
  const binding=route.bindings.find(row=>row.config_sha256===source?.job.config_sha256);
  if (!source || !binding || binding.subject.model_sha256!==route.performance_optimization.model_sha256 ||
      digest(binding.subject)!==digest(source.job.subject))
    throw Error('Independent repeat requires the exact passing Q2 candidate');
  const bytes=readFileSync(binding.config);
  if (digest(bytes)!==binding.config_sha256) throw Error('Changed independent repeat worker configuration');
  return {arm:'optimization-repeat',source_job_id:original.job_id,source_report_sha256:original.observation.receipt_digest,
    candidate:source.candidate,choices:source.job.matrix.choices,recipe:source.job.recipe,binding,
    comparison_digest:source.comparison_digest,config:JSON.parse(bytes)};
}

function dispatchEnd(c,route,pin,released,previous) {
  const settled=events(c,'engine_qualification_failed',pin);
  const settledIds=new Set([...released,...settled].map(row=>row.job_id));
  const reservations=events(c,'engine_qualification_reserved',pin);
  if (reservations.some(row=>!settledIds.has(row.job.job_id))) return null;
  const study=performanceStudyState(c,route,pin);
  const lastFailed=settled.some(row=>row.job_id===previous?.job.job_id);
  const candidate=standardLabCandidate(route,released);
  if (candidate) return {state:'Verified a passing candidate for the paired Lab.',status:'standard_lab_ready',
    done:true,qualification_enrollment:pin,qualification_incomplete:false,
    standard_lab_candidate:{job_id:candidate.job_id,report_sha256:candidate.observation.receipt_digest}};
  if (route.performance_phase==='optimization') {
    const passing=new Map(released.filter(row=>row.uc6?.result==='passed' &&
      row.observation.parity && row.observation.speed>=1000).map(row=>[row.job_id,row]));
    const repeated=reservations.find(row=>row.confirmation?.arm==='optimization-repeat' &&
      passing.has(row.job.job_id) && passing.has(row.confirmation.source_job_id));
    if (repeated) return {state:'Q2 optimization reached 1,000 tokens/s in two verified measurements.',
      done:true,qualification_enrollment:pin,qualification_incomplete:false,
      optimization_target_confirmed:{source_job_id:repeated.confirmation.source_job_id,repeat_job_id:repeated.job.job_id}};
  }
  if (reservations.length<route.max_jobs && study?.remaining!==0 && !lastFailed) return null;
  return {state:lastFailed?'Qualification stopped at a verified terminal Lab failure.':'Matrix qualification completed.',
    done:true,qualification_enrollment:pin,qualification_incomplete:released.length<route.max_jobs};
}

function genericSourceDiscovery(strategy) {
  return strategy?.action==='source' && strategy.source_cc===undefined && strategy.source_query===undefined;
}

function typedSourceRead(strategy) {
  return strategy?.action==='source' && strategy.source_cc===undefined && Boolean(engineSourceQuery(strategy.source_query));
}

function queueSourceQueryReply(c,pin,proposal,capability,authorized,allowedActions) {
  const key=digest(['cuda-source-query-result/1',pin,proposal.report_sha256,capability.query_ref.sha256]);
  const queued=read(c,'qualification-investigation/'+key);
  if (queued && c.store.resolve(queued.source_ref).refs[1]?.sha256!==proposal.ref.sha256) return null;
  return continueInvestigation(c,proposal,{investigation_key:key,decision_ready:true,
    result_ref:capability.query_ref,owner_ref:capability.result_ref,continuation:capability.continuation,
    eligible_actions:allowedActions,symptom:'Use the authenticated pinned source candidates and their limits to decide the next enrolled action.'},authorized);
}

export function loadEngineDispatch(file,{directory,config,model,labArtifacts,sourceAction,
  predictionDiscovery=input=>python('jiuwenswarm.factory.matrix_discovery',[],input),
  selectorRead=input=>python('jiuwenswarm.factory.factory_selector_source',[],input),
  matrixPrepare=input=>python('jiuwenswarm.factory.matrix_prediction',[],input)}) {
  const {route,pin,fixed,confirmation}=qualificationRoute(file);
  const managerArgs=['--manager-config',route.manager_config,'--manager-url',route.manager_url];
  const nativeFailure=async (c,reservation)=>read(c,'matrix-failed/'+reservation.job.job_id)??
    retainQualificationFailure(c,route,reservation,await python('jiuwenswarm.factory.managed_engine_failure',managerArgs,reservation.job));
  async function dispatchReservation(c,selection,authorized) {
    if (read(c,'matrix-delivered/'+selection.job.job_id)) return {state:'Waiting for the verified Lab observation.'};
    requirePhysicalAuthority(c,route,pin,authorized);
    installReservation(path.join(route.worker_root,'matrix-reservations'),selection.job);
    let result;
    try { result=await python('jiuwenswarm.factory.managed_engine_experiment',managerArgs,selection.job,960000); }
    catch (error) {
      const terminal=await nativeFailure(c,selection);
      if (!terminal) throw error;
      return {state:'Verified native terminal Lab failure retained.',job_id:selection.job.job_id};
    }
    const repeated=selection.confirmation??selection.native_counterfactual;
    if (repeated) {
      const report=JSON.parse(result.report_json);
      if (report.gpu_uuid!==repeated.gpu_uuid || report.timing!==repeated.timing)
        throw Error('Repeated measurement changed device or timing protocol');
    }
    const checked=scopeMeasurement(route,selection.job,result,
      selection.fixed_control??(repeated?.first_seen ? repeated : undefined));
    c.store.transaction(()=>{
      const id='matrix-delivered/'+selection.job.job_id, prior=read(c,id);
      if (prior && prior.delivery.report_sha256!==checked.delivery.report_sha256)
        throw Error('Conflicting terminal Lab report');
      if (!prior) {
        const response_ref=artifact(c,'rsi_engine_experiment_receipt',result,[selection.selection_ref]);
        c.store.appendEvent('engine_qualification_delivery',{...checked,response_ref,enrollment:pin,
          factory_id:c.factoryId,case_id:route.case_id,job_id:selection.job.job_id},{id});
      }
    });
    return {state:'Native Lab delivery completed. Waiting for the observer.',job_id:selection.job.job_id,
      request_id:checked.delivery.request_id};
  }
  const dispatch=async (c,proposal,{authorized,labArtifacts:attemptArchive,selectorEvidenceOnly=false,pendingRetrievals=[]})=>{
    if (c.factoryId!==route.factory_id || proposal.case_id!==route.case_id || !authorized() || !activeScope(c,route,pin))
      return null;
    if (sealedFile(file,pin).sha256!==pin) throw Error('Enrollment changed');
    const start=read(c,'matrix-qualification-start/'+pin);
    const seedOrObservation=proposal.evidence_ref && c.store.resolve(proposal.evidence_ref).payload.content;
    if (!start || !matchesEnrollment(c,pin,proposal.evidence_ref,seedOrObservation?.qualification) || !proposal.proposal?.strategy ||
        proposal.report_sha256!==seedOrObservation.report_sha256) return null;
    const wantsSelector=route.study_id && selectorSourceRequested(proposal.proposal);
    if (selectorEvidenceOnly) return wantsSelector
      ? retainSelectorSource(c,route,pin,proposal,seedOrObservation,authorized,selectorRead,pendingRetrievals) : null;
    const planned=events(c,'engine_qualification_reserved',pin);
    const previous=planned.at(-1);
    if (previous) {
      const measured=read(c,'matrix-delivered/'+previous.job.job_id);
      if (measured && measured.delivery.report_sha256===proposal.report_sha256)
        await release(c,route,pin,previous,measured,proposal,directory,config);
      else if(measured) return {state:'Waiting for DeepAgent to review the native Lab result.'};
      else {
        const terminal=await nativeFailure(c,previous);
        if (!terminal) return dispatchReservation(c,previous,authorized);
        const retry=reserveCollisionRetry(c,route,pin,previous,terminal,authorized);
        if (retry) return dispatchReservation(c,retry,authorized);
      }
    }
    const released=events(c,'engine_qualification_released',pin);
    const end=dispatchEnd(c,route,pin,released,previous);
    if (end) return end;
    const study=performanceStudyState(c,route,pin);
    requirePerformanceStage(route,fixed,study);
    const pairedRelease=previous?.pending_native_counterfactual && released.find(row=>row.job_id===previous.job.job_id);
    const offered=study?.allowedActions??route.allowed_actions;
    const ruledOut=study && seedOrObservation.qualification.owner_evidence?.screened_history_sha256 &&
      !seedOrObservation.qualification.eligible_actions?.includes('prediction_cc');
    let allowed_actions=offered.filter(item=>
      (!pairedRelease || warmupActions.has(item)) && (!ruledOut || item!=='prediction_cc'));
    const action=proposal.proposal.strategy.action;
    const ordinal=released.length+1;
    const optimizing=study?.stage==='optimization';
    let available;
    if (optimizing) {
      const reservations=c.store.events({type:'engine_qualification_reserved'}).map(row=>row.payload).filter(row=>
        row.factory_id===c.factoryId && row.case_id===route.case_id && row.study_id===route.study_id);
      const model_sha256=route.performance_optimization.model_sha256;
      const startingCandidateIds=route.prediction_context.history.map(row=>row.candidate.id);
      available=optimizationChoices(c,{case_id:route.case_id,model_sha256,enrollment:pin,reservations,released,
        initialUnseen:route.optimization_evidence.unseen_menu_rows,startingCandidateIds,
        allowRepeat:!route.performance_optimization.continuation});
      if ((action==='predict' && available.fresh===null) || (action==='profile' && available.rows===null && available.fresh!==0)) {
        const {selection,prediction_context}=nextInput(route,pin,ordinal,released,proposal);
        const preview=await matrixPrepare({action:'prepare',selection,prediction_context});
        const menu=preview.cdr_report?.prediction?.boundary?.menu;
        if (!preview.verification?.done || !Array.isArray(menu) || preview.subject_sha256!==route.approval_subject ||
            digest(preview.policy)!==digest(route.prediction_context.expected_policy))
          throw Error('Optimization requires an exact read-only native menu proof');
        const tried=new Set([...startingCandidateIds,...reservations.map(row=>row.job.matrix.candidate_id)]);
        const rows=freshOptimizationRows(menu,tried,model_sha256);
        available={...available,rows,fresh:rows.length};
      }
      allowed_actions=optimizationMeasurementActions(allowed_actions,available);
    }
    const exhausted=available?.fresh===0 && !available.repeatJobIds.length;
    const continueExhausted=reason=>{
      const key=digest(['optimization-menu-exhausted',pin,proposal.report_sha256,available.selection_ref?.sha256??null]);
      const queued=read(c,'qualification-investigation/'+key);
      if (queued) {
        const original=c.store.resolve(queued.source_ref).refs[1];
        if (original?.sha256===proposal.ref.sha256) return {state:'Same-case investigation queued.'};
      } else if (allowed_actions.length) {
        return continueInvestigation(c,proposal,{action,investigation_key:key,eligible_actions:allowed_actions,decision_ready:true,
          continuation:{optimization_menu_exhausted:true,fresh_native_choices:0,eligible_target_repeats:0,
            remaining_physical_jobs:study.remaining,reason},
          symptom:'No fresh native Q2 choice or qualifying repeat remains. Choose a specific enrolled source, capability or evidence action only if it can inform a new authorized measurement.'},authorized);
      }
      return {state:'The eligible native Q2 optimization menu is exhausted.',status:'optimization_menu_exhausted',
        reason,done:true,qualification_enrollment:pin,qualification_incomplete:true};
    };
    if (exhausted) {
      const reopened=sourceQueryRecovery(c,route,pin,proposal,seedOrObservation,allowed_actions,authorized);
      if (reopened) return reopened;
    }
    if (!allowed_actions.includes(action)) return exhausted?continueExhausted('No remaining native selection can support this action.'):
      {state:'The proposed '+action+' requires an enrolled owner.'};
    if (wantsSelector) {
      const result=await retainSelectorSource(c,route,pin,proposal,seedOrObservation,authorized,selectorRead,pendingRetrievals);
      if (exhausted && (result?.status==='available' || (result?.status==='pending' &&
          sameReportQAComplete(c,{case_id:route.case_id,report_sha256:proposal.report_sha256}))))
        return continueExhausted(result.state);
      return result;
    }
    const control=fixed && (study ? study.stage==='reference' : ordinal<=fixed.control.count) ? fixed : null;
    let retrieval;
    if (action==='retrieve_evidence') {
      const inquiry=proposal.proposal.strategy.inquiry;
      if (inquiry?.owner==='research') {
        const investigation_key=digest(['research-inquiry',pin,proposal.case_id,proposal.report_sha256,
          seedOrObservation.qualification.selection?.sha256??null]);
        if (exhausted && read(c,'qualification-investigation/'+investigation_key))
          return continueExhausted('This research question already has a retained same-report investigation.');
        return continueInvestigation(c,proposal,{action,question:inquiry.question,investigation_key,
          ...(exhausted && {eligible_actions:allowed_actions})},authorized);
      }
      if (inquiry) return {state:'The enrolled QA owner must resolve this inquiry.',action};
      if (exhausted && events(c,'engine_qualification_evidence_retrieved',pin).some(row=>
          row.case_id===route.case_id && row.report_sha256===proposal.report_sha256 && row.status==='verified'))
        return continueExhausted('Native evidence for this exact report is already retained.');
      const source=attemptArchive??labArtifacts??(process.env.RSI_LAB_ARTIFACTS_DIR &&
        new LabArtifactSource(process.env.RSI_LAB_ARTIFACTS_DIR));
      retrieval=await retainNativeRetrieval(c,pin,proposal,seedOrObservation,source,authorized);
      if (retrieval.status!=='verified') return exhausted && retrieval.status==='unavailable'
        ? continueExhausted(retrieval.state) : {state:retrieval.state,action};
      if (!(control && study?.stage==='reference' && route.study_id)) {
        // QA can resume the original investigation with the same evidence reference.
        // A second generic lookup cannot be satisfied by queuing that consumed key again.
        const attached=seedOrObservation.evidence_refs?.some(ref=>ref.sha256===retrieval.result_ref.sha256);
        if (attached && read(c,'qualification-investigation/'+retrieval.investigation_key)) {
          const offered=seedOrObservation.qualification.eligible_actions??allowed_actions;
          const next=allowed_actions.filter(item=>item!=='retrieve_evidence' && offered.includes(item));
          if (!next.length) return {state:'This report already has verified native evidence and no other eligible strategy.'};
          return continueInvestigation(c,proposal,{
            investigation_key:digest(['native-evidence-decision/1',retrieval.investigation_key]),
            continuation:retrieval.continuation,eligible_actions:next,decision_ready:true,
            symptom:'The native evidence is verified. Preserve unresolved findings and choose another eligible strategy.'
          },authorized);
        }
        return continueInvestigation(c,proposal,{...retrieval,...(exhausted && {eligible_actions:allowed_actions})},authorized);
      }
      const {timing,quality,device}=retrieval.continuation;
      if (timing.verified!==true || quality.parity!==true || quality.stable!==true ||
          device.gpu_uuid!==fixed.gpu_uuid || device.executable_sha256!==fixed.binding.subject.executable_sha256 ||
          device.model_sha256!==fixed.binding.subject.model_sha256 || device.workloads_sha256!==route.workloads_sha256 ||
          device.reference_sha256!==fixed.binding.reference_sha256)
        return {state:'Fixed reference awaits a verified passing comparator on the enrolled physical subject.',action};
      requirePhysicalAuthority(c,route,pin,authorized);
    }
    if (control && !retrieval && !['predict','profile'].includes(action))
      return {state:'Waiting for a measured action on the enrolled stock control.',action};
    const prior=seedOrObservation.qualification;
    if (exhausted && genericSourceDiscovery(proposal.proposal.strategy) && genericSourceDiscovery(prior.prior_strategy) &&
        prior.owner_evidence && !prior.owner_evidence.optimization_menu_exhausted)
      return continueExhausted('The source owner already supplied this same-report discovery evidence.');
    const predictionContext=action==='prediction_cc'
      ? nextInput(route,pin,released.length+1,released,proposal).prediction_context : null;
    const studyPrediction=Boolean(predictionContext && route.study_id && study?.stage==='search');
    const capability=await dispatchCapabilityStrategy(c,proposal,{enrollment:{...route,allowed_actions},authorized,model,sourceAction,
      ...(predictionContext && {predictionContext,discover:predictionDiscovery}),
      ...(studyPrediction && {admitAuthor:studyPredictionAuthor(c,{route,pin,predictionContext,authorized})})});
    if (studyPrediction && capability?.failure) {
      const continuation=predictionStudyFeedback(c,route,{predictionContext,capability});
      const investigation_key=digest(['prediction-study-screen',pin,proposal.case_id,proposal.report_sha256,
        continuation.screened_history_sha256,capability.result_ref?.sha256??continuation.code]);
      return continueInvestigation(c,proposal,{action,continuation,investigation_key,decision_ready:true,
        eligible_actions:allowed_actions.filter(item=>item!=='prediction_cc'),
        ...(capability.result_ref?{result_ref:capability.result_ref}:{owner_ref:capability.request_ref})},authorized);
    }
    if (capability?.status==='source_query_read') {
      const queued=queueSourceQueryReply(c,pin,proposal,capability,authorized,allowed_actions);
      return queued??(exhausted?continueExhausted('This exact source query already has an authenticated same-report reply.'):
        {state:'This exact source query already has an authenticated same-report reply.'});
    }
    if (capability?.status==='needs_source_proposal') {
      const key=digest([proposal.case_id,proposal.ref,capability.result_ref??action]);
      if (exhausted && genericSourceDiscovery(proposal.proposal.strategy) &&
          genericSourceDiscovery(seedOrObservation.qualification.prior_strategy) &&
          seedOrObservation.qualification.owner_evidence &&
          digest(seedOrObservation.qualification.owner_evidence)===digest(capability.continuation))
        return continueExhausted('The source owner already supplied this same-report discovery evidence.');
      return continueInvestigation(c,proposal,{...capability,investigation_key:key,
        ...(exhausted && {eligible_actions:allowed_actions})},authorized);
    }
    if (capability && (action==='prediction_cc' ||
        (action==='planner_change' && route.capabilities?.component?.planner?.planner_trial===true) ||
        (study?.stage==='optimization' && ['source','cc_create'].includes(action) && capability.status==='awaiting_activation'))) {
      // The supervisor must not wait for a Lab wave when the next step is review.
      // Keep author output and candidate bytes out of the public status projection.
      return {state:capability.state,status:capability.status,action,trial_enrollment:pin,
        request_ref:capability.request_ref,...(capability.result_ref && {result_ref:capability.result_ref})};
    }
    if (capability && !capability.continue_matrix) {
      if (exhausted && capability.status==='pending' && !capability.state.includes('awaits owner delivery'))
        return continueExhausted(capability.state);
      return capability;
    }
    if (optimizing && capability?.profile_config_sha256 && available.rows &&
        !available.rows.some(row=>route.bindings.some(binding=>
          capability.profile_config_sha256.includes(binding.config_sha256) &&
          Object.entries(binding.choices).every(([slot,value])=>row.choices[slot]===value))))
      return continueInvestigation(c,proposal,{action,decision_ready:true,
        investigation_key:digest(['optimization-profile-menu',pin,proposal.report_sha256,available.selection_ref?.sha256??null]),
        eligible_actions:allowed_actions.filter(item=>item!=='profile'),
        continuation:{reason:'No fresh eligible Q2 choice has the requested instrumentation.'}},authorized);
    if (action!=='predict' && !capability?.continue_matrix && !retrieval)
      return {state:'Waiting for the enrolled '+action+' owner.',action};
    if (!authorized()) return null;
    const arm=confirmation ? confirmationArms(c,route,confirmation).find(row=>row.arm===confirmation.order[ordinal-1])
      : action==='predict'?optimizationRepeat(c,route,pin,released):null;
    const comparison=pairedRelease && nativeCounterfactualArm(c,route,previous,pairedRelease);
    const selection=await reserve(c,route,pin,ordinal,released,proposal,authorized,capability?.profile_config_sha256,
      control,retrieval,arm,comparison);
    return dispatchReservation(c,selection,authorized);
  };

  dispatch.recoverLostSourceQuery=async(c,latest,{authorized})=>{
    if (route.performance_phase!=='optimization' || !route.allowed_actions.includes('source') ||
        !route.capabilities?.source?.autonomous || c.factoryId!==route.factory_id || !authorized() ||
        !activeScope(c,route,pin) || c.hasBlockingModelInvocation?.() ||
        latest.case_id!==route.case_id || !['source','retrieve_evidence'].includes(latest.proposal?.strategy?.action)) return null;
    if (sealedFile(file,pin).sha256!==pin) throw Error('Enrollment changed');
    if (!read(c,'matrix-qualification-start/'+pin) || !sameReportQAComplete(c,latest)) return null;
    const released=events(c,'engine_qualification_released',pin).findLast(row=>
      row.case_id===route.case_id && row.observation?.receipt_digest===latest.report_sha256 && row.uc6?.result==='passed');
    if (!released || events(c,'engine_qualification_released',pin).at(-1)?.job_id!==released.job_id) return null;

    const candidates=new Map(c.store.events({type:'engine_improvement_proposed'}).map(row=>row.payload)
      .filter(row=>row.factory_id===c.factoryId && row.case_id===route.case_id &&
        row.report_sha256===latest.report_sha256 && typedSourceRead(row.proposal?.strategy)).map(row=>[row.ref.sha256,row]));
    const skips=c.store.events({type:'engine_improvement_requested'}).map(row=>row.payload).filter(row=>
      row.factory_id===c.factoryId && row.case_id===route.case_id && row.report_sha256===latest.report_sha256 &&
      row.key && read(c,'qualification-investigation/'+row.key));
    for (const skipped of skips.toReversed()) {
      const source=c.store.resolve(skipped.source_ref);
      const observation=source.payload.content, prior=observation.qualification;
      const original=candidates.get(source.refs[1]?.sha256);
      if (!original || source.factory_id!==c.factoryId || prior?.enrollment!==pin ||
          !prior.owner_evidence?.optimization_menu_exhausted ||
          prior.owner_evidence.reason!=='The source owner already supplied this same-report discovery evidence.' ||
          digest(prior.prior_strategy??null)!==digest(original.proposal.strategy) ||
          source.refs[0]?.sha256!==original.evidence_ref.sha256 ||
          (typedSourceRead(latest.proposal.strategy) && latest.ref.sha256!==original.ref.sha256)) continue;

      const id='capability-strategy/'+digest([c.factoryId,route.case_id,original.ref.sha256]);
      if (read(c,id)) continue;
      const originalEvidence=c.store.resolve(original.evidence_ref);
      if (originalEvidence.factory_id!==c.factoryId || originalEvidence.payload.content.report_sha256!==original.report_sha256 ||
          originalEvidence.payload.content.qualification?.enrollment!==pin) continue;
      const actions=route.allowed_actions.filter(action=>prior.eligible_actions?.includes(action));
      if (!actions.includes('source')) continue;
      const capability=await dispatchCapabilityStrategy(c,original,{enrollment:{...route,allowed_actions:actions},authorized,sourceAction});
      if (capability?.status!=='source_query_read') return capability??null;
      const queued=queueSourceQueryReply(c,pin,original,capability,authorized,actions);
      return queued??{state:'The exact skipped source query has a retained same-report reply.'};
    }
    return null;
  };
  return dispatch;
}
