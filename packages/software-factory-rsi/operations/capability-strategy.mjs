import {readFileSync} from 'node:fs';
import {artifact} from '../integrations/m2/assess.js';
import {digest} from '../rsi/records/index.js';
import {sendDiagnosisProposal} from './cc-handoff.mjs';
import {createOptimization} from './optimization-cc.mjs';
import {routeSchedulerChange,validateRetainedTrial} from './scheduler-change.mjs';
import {trialModel} from './trial-model.mjs';
import {inspectPlannerOwnerRequest,trialPlannerOwnerRequest} from './planner-admission.mjs';
import {engineSourceQuery} from './engine-improvement-guide.mjs';
import {invokeSourceAction} from './source-actions.mjs';

const supported=new Set(['profile','source','cc_create','cc_repair','scheduler_change','planner_change','prediction_cc']);
const read=(c,id)=>{
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  return row && JSON.parse(row.payload);
};

function retain(c,id,kind,payload,refs,authorized) {
  return c.store.transaction(()=>{
    const previous=read(c,id);
    if (previous) return previous;
    if (!authorized()) throw Error('Capability action authority expired');
    const ref=artifact(c,kind,payload,refs,'orchestrator');
    const row={...payload,ref};
    c.store.appendEvent(kind,row,{id});
    return row;
  });
}

function receiptFor(c,event) {
  const delivered=c.store.events({type:'engine_qualification_delivery'}).map(row=>row.payload)
    .find(row=>row.factory_id===c.factoryId && row.case_id===event.case_id &&
      row.delivery.report_sha256===event.report_sha256);
  return delivered?.response_ref?{delivered,record:c.store.resolve(delivered.response_ref)}:null;
}

function instrumentedProfiles(enrollment) {
  return (enrollment.bindings??[]).filter(binding=>{
    if (!binding.config) return false;
    const bytes=readFileSync(binding.config);
    if (digest(bytes)!==binding.config_sha256) throw Error('Profile enrollment changed');
    const config=JSON.parse(bytes);
    return Boolean(config.instrumentation || config.cuda_op_probe);
  }).map(binding=>binding.config_sha256);
}

async function readSourceQuery(c,event,{route,evidence,query,binding,native,request,sourceAction,authorized}) {
  const {delivered,record}=native, receipt=record.payload.content;
  const reserved=c.store.events({type:'engine_qualification_reserved'}).map(row=>row.payload).find(row=>
    row.factory_id===c.factoryId && row.case_id===event.case_id && row.enrollment===delivered.enrollment &&
    row.job.job_id===delivered.job_id);
  if (record.factory_id!==c.factoryId || record.payload.artifact_type!=='rsi_engine_experiment_receipt' ||
      !reserved || receipt.request.job_id!==delivered.job_id || digest(reserved.job)!==digest(receipt.request) ||
      digest(receipt.managed)!==digest(delivered.delivery) ||
      !record.refs.some(ref=>digest(ref)===digest(reserved.selection_ref)) ||
      reserved.job.subject.model_sha256!==evidence.report.model_sha256 ||
      binding.subject.executable_sha256!==receipt.build.executable_sha256 ||
      receipt.managed.report_sha256!==event.report_sha256)
    throw Error('Source query differs from the immutable measured Factory and Lab case');
  const id='factory-source-query/'+digest([c.factoryId,event.case_id,event.report_sha256,binding.config_sha256,query]);
  let saved=read(c,id);
  if (!saved) {
    const result=await sourceAction('discover',{route,evidence:{...evidence,source_query:query},authorized});
    const finding=result?.evidence, operation=finding?.operation;
    const exactOperation=operation && digest({op:operation.op,shape:operation.shape})===digest(query);
    const exactMeasurement=finding && finding.job_id===delivered.job_id &&
      finding.measurement_sha256===receipt.report_sha256 &&
      finding.executable_sha256===receipt.build.executable_sha256 && finding.gpu_uuid===evidence.report.gpu_uuid &&
      finding.model_sha256===evidence.report.model_sha256 && finding.workloads_sha256===evidence.report.workloads_sha256;
    if (result?.schema!=='factory.engine-cuda-source-inspection/1' ||
        !['static_candidates','unavailable'].includes(result.status) ||
        digest(result.query??null)!==digest(query) || result.report_sha256!==event.report_sha256 ||
        result.parent_head_tree!==receipt.build.head_tree || result.parent_config_sha256!==binding.config_sha256 ||
        !Array.isArray(result.candidates) || result.candidates.length>5 ||
        (result.status==='static_candidates')!==(result.candidates.length>0) ||
        (finding && !exactMeasurement) || (result.status==='static_candidates' && !exactOperation) ||
        (operation && !exactOperation) || result.resolved_dispatch?.status!=='unavailable' || Buffer.byteLength(JSON.stringify(result))>11999)
      throw Error('Native source query returned mismatched or unbounded evidence');
    saved=retain(c,id,'rsi_factory_source_query',{
      factory_id:c.factoryId,case_id:event.case_id,report_sha256:event.report_sha256,query,result,
    },[delivered.response_ref,reserved.selection_ref,request.ref],authorized);
  }
  const result=saved.result;
  return {state:'Pinned source inspection retained for same-case review.',status:'source_query_read',
    query_ref:saved.ref,continuation:{schema:'rsi.factory-source-query/1',status:'verified',
      case_id:event.case_id,report_sha256:event.report_sha256,source_ref:saved.ref,query,
      query_status:result.status,parent_head_tree:result.parent_head_tree,parent_config_sha256:result.parent_config_sha256,
      ...(result.evidence && {evidence:result.evidence}),resolved_dispatch:result.resolved_dispatch,...(result.reason && {reason:result.reason}),
      candidates:result.candidates.slice(0,2),total_candidates:result.candidates.length}};
}

async function sourceStrategy(c,event,enrollment,strategy,{authorized,model,sourceAction,request,pending}) {
  const settings=enrollment.capabilities?.source;
  const native=receiptFor(c,event), receipt=native?.record.payload.content;
  if (!settings || !receipt || receipt.managed?.report_sha256!==event.report_sha256)
    return pending('Source work requires a verified native receipt and an enrolled source owner.');
  const report=JSON.parse(receipt.report_json);
  if (!report.parity || !report.stable || digest(receipt.report_json)!==receipt.report_sha256)
    return pending('Source work requires a stable parity-passing parent.');
  const binding=enrollment.bindings.find(row=>row.config_sha256===receipt.request.config_sha256);
  if (!binding || binding.subject.head_tree!==receipt.build.head_tree)
    throw Error('Source enrollment differs from the measured parent');
  const route={...receipt.build,case_id:event.case_id,factory_id:c.factoryId,gpu_uuid:report.gpu_uuid,
    config_sha256:binding.config_sha256,source:{...settings,parent_config:binding.config}};
  if (strategy.action==='source') delete route.source.optimization;
  const evidence={job_id:receipt.request.job_id,report_sha256:receipt.report_sha256,report,
    recipe:receipt.request.recipe,managed:receipt.managed,excluded_edits:settings.excluded_edits??[]};
  let sourceCC=strategy.source_cc, qualification;
  if (strategy.source_query!==undefined) {
    const query=engineSourceQuery(strategy.source_query);
    if (!query || strategy.action!=='source' || sourceCC!==undefined)
      throw Error('Source query requires a separate read-only source action');
    return readSourceQuery(c,event,{route,evidence,query,binding,native,request,sourceAction,authorized});
  }
  if (strategy.action==='source' && (settings.ranked_cuda || sourceCC?.cuda_target))
    route.adaptive={tested:settings.tested_cuda??[]};
  if (strategy.action==='source' && !sourceCC) {
    const observed=await sourceAction('discover',{route,evidence,authorized});
    return {state:'Tracked source evidence retained for same-case review.',status:'needs_source_proposal',
      continuation:observed};
  }
  if (sourceCC?.cuda_target) {
    const observed=await sourceAction('discover',{route,evidence,authorized});
    const target=observed.ranking?.target;
    if (!target || digest({op:target.op,shape:target.shape})!==digest(sourceCC.cuda_target))
      return pending('The CUDA operation and shape lack a verified dispatch observation.');
    route.adaptive={...route.adaptive,ranked_cuda:true,gpu_target:sourceCC.cuda_target};
  }
  if (strategy.optimization) {
    if (!settings.optimization || (!model && !(process.env.RSI_DIAGNOSIS_MODEL??process.env.FACTORY_ACTOR_MODEL)))
      return pending('CC Factory qualification roles are unavailable.');
    qualification=await createOptimization(c,route,
      {recipe:receipt.request.recipe,correct:true,report_sha256:event.report_sha256},receipt,
      {payload:{receipt:request.ref,native_receipt:receipt.managed}},
      {decision:strategy.optimization,proposalRef:event.ref,model,authorized});
    sourceCC=await sourceAction('optimize',{route,evidence:qualification,authorized});
  }
  const candidate=await sourceAction('stage',{route,proposal:sourceCC,evidence,authorized});
  return {state:'Candidate build retained for independent approval.',status:'awaiting_activation',
    candidate,...(qualification && {qualification_ref:qualification.ref})};
}
async function predictionStrategy(c,event,{authorized,model,request,pending,predictionContext,discover,admitAuthor}) {
  if (!discover || predictionContext?.case_id!==event.case_id)
    return pending('An enrolled matrix history is required for a prediction trial.');
  const prepare={action:'prepare',prediction_context:predictionContext};
  const prepared=await discover(prepare);
  if (prepared.status==='insufficient_evidence') return {...pending(prepared.reason),
    failure:{code:'insufficient_evidence',reasons:[prepared.reason]}};
  const {brief,brief_sha256}=prepared;
  if (prepared.status!=='ready' || brief?.schema!=='factory.matrix-author-brief/1' ||
      brief.case_id!==event.case_id || brief.campaign_id!==predictionContext.campaign_id ||
      !/^[a-f0-9]{64}$/.test(brief_sha256)) throw Error('Prediction brief differs from the enrolled case');
  const blocked=admitAuthor?.({request_ref:request.ref,brief_sha256});
  if (blocked) return {...pending(blocked.reason),failure:{code:blocked.code,reasons:[blocked.reason]}};
  const finding_ref=artifact(c,'matrix_author_brief',{brief,brief_sha256},[request.ref],'orchestrator');
  // No diagnosis text, later rows, policy controls or files cross this boundary.
  const role='prediction_cc';
  const input=JSON.stringify({role,brief,instruction:
    'Design one forecast rule to address the observed chronological errors. Return only a JSON definition '+
    'following brief.grammar, including a falsifiable hypothesis, an accurate public method citation and '+
    'a numeric forecast expression using additive or quadratic_ridge. If no supportable method or citation '+
    'is available, return {"abstain":true}. Do not give an activation or deployment instruction.'});
  const {text,result_ref:author_ref}=await trialModel(c,model)({role,case_id:event.case_id,request_ref:request.ref,
    finding_ref,input,timeout:70000,maxBuffer:8192,maxContext:120000,authorized});
  if (!authorized()) throw Error('Prediction trial authority expired');
  const rejected=(code,reason)=>({status:'rejected',state:reason,author_ref,finding_ref,
    failure:{code,reasons:[reason]}});
  let definition;
  try {definition=JSON.parse(text);} catch {return rejected('invalid_author_reply','Prediction author returned invalid JSON.');}
  if (definition?.abstain===true)
    return rejected('author_abstained','Prediction author abstained because the available evidence did not support a method or citation.');
  const result=await discover({...prepare,action:'qualify',definition,brief_sha256,author_sha256:author_ref.sha256});
  if (result.status==='rejected') {
    if (typeof result.error!=='string' || !result.error.trim() || result.error.length>512)
      throw Error('Independent prediction screening did not return its rejection reason');
    return rejected('screen_rejected',result.error.trim());
  }
  const {candidate,comparison}=result;
  if (result.status!=='qualified_for_isolated_trial' || candidate?.author_sha256!==author_ref.sha256 ||
      candidate.brief_sha256!==brief_sha256 || candidate.case_id!==event.case_id ||
      candidate.origin_campaign_id!==brief.campaign_id || digest(candidate.definition)!==digest(definition) ||
      !/^[a-f0-9]{64}$/.test(candidate.revision) || !comparison)
    throw Error('Prediction trial does not match the metered author and released brief');
  return {status:result.status,state:'Prediction technically qualified for an isolated trial. Review the developmental comparison. Activation requires a separate grant.',
    author_ref,finding_ref,candidate,comparison};
}

async function routeOwner(c,event,enrollment,action,authorized,pending,request,model) {
  const owner=action==='scheduler_change'?'scheduler':'planner';
  const settings=enrollment.capabilities?.component?.[owner];
  if (!settings?.finding_ref) return pending('A verified first-divergence finding is required by the '+owner+' owner.');
  const finding=c.store.resolve(settings.finding_ref);
  const {diagnosis,run_id}=finding.payload.content;
  if (finding.factory_id!==c.factoryId || finding.payload.artifact_type!=='scheduler_component_diagnosis' ||
      diagnosis?.owner!==owner || run_id!==event.native_factory_run_id)
    throw Error('Owner finding does not bind the same native Factory run');
  if (owner==='planner') {
    if (!settings.settings?.defect || !authorized()) return pending('The Planner owner replay is not enrolled.');
    if (settings.planner_trial===true) return trialPlannerOwnerRequest(c,settings,{
      run_id,case_id:event.case_id,request_ref:request.ref,authorized,model:trialModel(c,model)});
    const trial=await inspectPlannerOwnerRequest(settings.settings,run_id);
    return {state:'Planner owner replay retained for independent review.',
      status:'awaiting_planner_owner',owner_finding:settings.finding_ref,owner_replay:trial};
  }
  const packet=c.store.resolve(settings.evidence_ref).payload.content;
  if (!authorized()) return pending('Scheduler action authority expired.');
  const routed=await routeSchedulerChange(c,settings.settings,packet,settings.binding,diagnosis,settings.finding_ref);
  if (!routed) return pending('The verified Scheduler boundary does not support the change.');
  return {state:'Scheduler owner request retained.',status:routed.status,
    owner_request:routed.ref,owner_result:routed.result??null};
}

export async function dispatchCapabilityStrategy(c,event,{
  enrollment,authorized,model,sourceAction=invokeSourceAction,predictionContext,discover,admitAuthor,
}={}) {
  const strategy=event.proposal?.strategy;
  if (!supported.has(strategy?.action)) return null;
  if (!authorized() || c.factoryId!==enrollment.factory_id || event.factory_id!==c.factoryId ||
      event.case_id!==enrollment.case_id || !enrollment.allowed_actions.includes(strategy.action)) return null;
  const advice=c.store.resolve(event.ref);
  const source=c.store.resolve(event.evidence_ref);
  const studyScope=c.status().budget?.study_scope;
  if (studyScope && (studyScope.case_id!==event.case_id ||
      source.payload.content.qualification?.enrollment!==studyScope.enrollment_sha256))
    throw Error('Capability action must cite the authorized study enrollment');
  if (advice.factory_id!==c.factoryId || source.factory_id!==c.factoryId ||
      digest(advice.payload.content.improvement)!==digest(event.proposal) ||
      source.payload.content.report_sha256!==event.report_sha256)
    throw Error('Capability action differs from the immutable case proposal and report');
  const action=strategy.action;
  const key='capability-strategy/'+digest([c.factoryId,event.case_id,event.ref.sha256]);
  const request=retain(c,key,'rsi_capability_requested',{
    factory_id:c.factoryId,case_id:event.case_id,run_id:event.run_id,report_sha256:event.report_sha256,
    action,strategy,proposal_ref:event.ref,evidence_ref:event.evidence_ref,
  },[event.ref,event.evidence_ref],authorized);
  const prior=read(c,key+'/result');
  if (prior) {
    // A case retry must pass the same evidence checks as a direct Scheduler retry.
    if (action==='scheduler_change' && prior.result.status!=='requested') {
      const receipt=await validateRetainedTrial(c,prior.result.owner_request,prior.result.owner_result);
      if (receipt.run_id!==event.native_factory_run_id || receipt.status!==prior.result.status)
        throw Error('Scheduler trial differs from the retained case or native run');
    }
    return {...prior.result,action,request_ref:request.ref,result_ref:prior.ref};
  }
  const pending=reason=>({state:reason,action,status:'pending',request_ref:request.ref});
  let result;
  if (action==='prediction_cc') {
    result=await predictionStrategy(c,event,{authorized,model,request,pending,predictionContext,discover,admitAuthor});
  } else if (action==='profile') {
    const configs=instrumentedProfiles(enrollment);
    if (!configs.length) return pending('No authorized instrumented worker covers this case.');
    result={continue_matrix:true,profile_config_sha256:configs};
  } else if (action==='source' || (action==='cc_create' && strategy.optimization)) {
    result=await sourceStrategy(c,event,enrollment,strategy,{authorized,model,sourceAction,request,pending});
  } else if (action==='cc_create' || action==='cc_repair') {
    const routes=enrollment.capabilities?.cc_routes??[];
    if (!advice.payload.content.cc_request || !routes.length)
      return pending('The CC Factory request needs a validated capsule target and enrolled owner.');
    await sendDiagnosisProposal(c,routes,undefined,authorized,event.ref);
    const sent=read(c,'cc-diagnosis-sent/'+event.ref.sha256);
    if (!sent) return pending('The CC Factory request awaits owner delivery or capsule resolution.');
    result={state:'CC Factory received the request for independent qualification.',
      status:'submitted',proposal_id:sent.proposal_id};
  } else {
    result=await routeOwner(c,event,enrollment,action,authorized,pending,request,model);
  }
  if (result.status==='pending') return result;
  const saved=retain(c,key+'/result','rsi_capability_result',{
    factory_id:c.factoryId,case_id:event.case_id,action,result,
  },[request.ref,...[result.finding_ref,result.author_ref,result.query_ref].filter(Boolean)],authorized);
  return {...saved.result,action,request_ref:request.ref,result_ref:saved.ref};
}
