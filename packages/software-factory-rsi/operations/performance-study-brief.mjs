import {digest} from '../rsi/records/index.js';
import {confirmationArms} from './confirmation-study.mjs';
import {qualificationRoute} from './qualification-wave.mjs';
import {studyPredictionAttempts,studyPredictionAuthorLimit} from './prediction-study-continuation.mjs';
import {optimizationChoices,optimizationMeasurementActions} from './optimization-choices.mjs';

const records=(c,type)=>c.store.events({type}).map(row=>row.payload);

function qaForReport(c,request) {
  const replies=new Map(records(c,'case_qa_reply')
    .filter(row=>row.factory_id===c.factoryId && row.case_id===request.case_id).map(row=>[row.key,row]));
  const waits=records(c,'case_qa_wait').filter(row=>row.factory_id===c.factoryId &&
    row.case_id===request.case_id && row.report_sha256===request.report_sha256);
  const completed=[], pending=[];
  for (const wait of waits) {
    const reply=replies.get(wait.key);
    const answer=reply?.ref && c.store.resolve(reply.ref).payload.content;
    const owner=wait.factory_route_pin?'factory':'report';
    if (answer?.report_sha256===request.report_sha256 && answer.case_id===request.case_id)
      completed.push({owner,sha256:reply.ref.sha256});
    else pending.push(owner);
  }
  return {completed,pending};
}

function activeConfirmation(c,{transfer,scope,budget,reservations,released,delivered,confirmationFile,allowedActions}) {
  const amendment=transfer?.confirmation_amendment;
  if (transfer?.phase!=='confirmation' || !amendment) return null;
  const {order,model_sha256,selection_rule}=amendment;
  const rows=[...reservations.values()].filter(row=>row.enrollment===scope.enrollment_sha256 &&
    row.performance_phase==='confirmation');
  const byJob=new Map(delivered.map(row=>[row.job_id,row]));
  const failed=new Set(records(c,'engine_qualification_failed').filter(row=>row.factory_id===c.factoryId &&
    row.case_id===scope.case_id && row.enrollment===scope.enrollment_sha256).map(row=>row.job_id));
  const pending=rows.find(row=>!released.has(row.job.job_id) && !failed.has(row.job.job_id));
  const currentReceipt=pending && byJob.get(pending.job.job_id);
  const settled=rows.filter(row=>released.get(row.job.job_id)?.uc6?.result==='passed');
  const highest=Math.max(0,...rows.map(row=>row.number));
  const ordinal=pending?pending.number:highest+1;
  const prior=records(c,'qualification_study_scope_transferred').findLast(row=>row.factory_id===c.factoryId &&
    row.budget_id===budget.id && row.phase==='search' &&
    row.successor?.enrollment_sha256===transfer.previous.enrollment_sha256);
  let arms=[], actions=allowedActions, protocol, source_status='sealed arm file unavailable';
  if (confirmationFile) {
    const {pin,route,confirmation}=qualificationRoute(confirmationFile);
    if (pin!==scope.enrollment_sha256 || pin!==transfer.approval_subject || route.factory_id!==c.factoryId ||
        route.case_id!==scope.case_id || route.study_id!==scope.id || route.performance_phase!=='confirmation' ||
        !confirmation || digest(route.confirmation_amendment??null)!==digest(amendment) ||
        digest(confirmation.order)!==digest(order) || confirmation.policy.revision!==transfer.candidate_revision)
      throw Error('Active confirmation brief differs from the exact human-approved enrollment');
    const verified=confirmationArms(c,route,confirmation);
    protocol=verified[0].config;
    arms=verified.map(arm=>{
      const source=reservations.get(arm.source_job_id), report=released.get(arm.source_job_id);
      const delivery=byJob.get(arm.source_job_id);
      if (!source || !report || !delivery || source.job.subject.model_sha256!==model_sha256 ||
          report.request_id!==delivery.delivery.request_id ||
          report.observation.receipt_digest!==arm.source_report_sha256 || report.uc6.result!=='passed')
        throw Error('Active confirmation arm differs from its exact passed source receipt');
      return {arm:arm.arm,physical_wave:source.physical_wave??source.job.matrix.wave,
        source_job_id:arm.source_job_id,request_id:report.request_id,report_sha256:arm.source_report_sha256,
        selection_ref:source.selection_ref,measurement_ref:delivery.response_ref,uc6_sha256:report.uc6.junit_sha256,
        choices:arm.choices,tok_s:report.observation.speed,parity:report.observation.parity};
    });
    actions=route.allowed_actions;
    source_status='exact source arms verified with passed UC6';
  }
  return {
    status:'active human-approved same-pack confirmation',source_status,selection_rule,model_sha256,
    human_scope:{budget_id:budget.id,enrollment_sha256:scope.enrollment_sha256,approval_subject:transfer.approval_subject,
      approval_id:transfer.approval_id,operator_id:transfer.operator_id,decision_ref:transfer.decision_ref},
    order,source_arms:arms,protocol,allowed_actions:actions,
    uc6_released: settled.map(row=>({ordinal:row.number,arm:order[row.number-1],
      report_sha256:released.get(row.job.job_id).observation.receipt_digest})),
    current_pending:pending ? {ordinal:pending.number,arm:order[pending.number-1],physical_wave:pending.physical_wave??pending.job.matrix.wave,
      job_id:pending.job.job_id,status:currentReceipt?'Lab report received; UC6 pending':'Lab report pending',
      ...(currentReceipt && {request_id:currentReceipt.delivery.request_id,report_sha256:currentReceipt.delivery.report_sha256})}:null,
    next_expected:ordinal<=order.length?{ordinal,arm:order[ordinal-1],state:pending?'already reserved':'awaiting reservation'}:null,
    next_after_pending:pending && ordinal<order.length?{ordinal:ordinal+1,arm:order[ordinal]}:null,
    ...(prior?.followthrough && {historical_confirmation:{status:'superseded by the active human approval',
      approval_subject:prior.approval_subject,selection_rule:prior.followthrough.selection_rule}}),
    guidance:'The current human approval assigns the remaining four slots to this fixed ABBA sequence. Predict advances its eligible sealed arm. Profile uses only the enrolled arm. Retrieve evidence for a specific gap in this Q2 confirmation. Historical search samples and Q4 measurements remain context.',
  };
}

const actionMeaning={
  reference:'Predict advances the prescribed historical reference on the enrolled physical subject. The operator fixed that recipe. Profile requires a requested observable and an instrumented worker. Another read of measurements cannot create a synchronized trace.',
  stock:'Predict advances the next distinct option selected by native Roofline. Profile requires a diagnostic question that an enrolled instrumented option can answer. Use the actual menu, native estimate and released measurements to distinguish ranking errors from engine bottlenecks.',
  search:'Predict uses the currently admitted ranker on untried eligible options. A supported blind spot may justify a prediction CC, a localized source hypothesis, or an enrolled capability change. Independent qualification and human approval govern activation and future use.',
  confirmation:'Use the enrolled confirmation arm and the same client timing and correctness protocol. Evaluate the retained evidence before crediting an improvement.',
  optimization:'Use the verified same-pack confirmation and exact Q2 report to choose an eligible new acquisition, profiling or source discovery. Predict advances the approved Q2 ranker and independently repeats a new passing observation at or above 1,000 tokens/s while slots remain. A distinct build or capability needs a separate activation decision.',
};

export function performanceStudyBrief(c,request,evidence,{factorySelection,
  confirmationFile=process.env.RSI_ENGINE_QUALIFICATION_ENROLLMENT}={}) {
  const budget=c.status().budget, scope=budget?.study_scope;
  if (!scope || request.case_id!==scope.case_id || evidence.report_sha256!==request.report_sha256 ||
      evidence.qualification?.enrollment!==scope.enrollment_sha256) return null;
  const inCase=row=>row.factory_id===c.factoryId && row.case_id===scope.case_id;
  const inStudy=row=>inCase(row) && row.study_id===scope.id;
  const starts=records(c,'engine_qualification_started').filter(inStudy);
  const start=starts.find(row=>row.enrollment===scope.enrollment_sha256);
  const cap=start?.performance_study;
  if (!cap) return null;
  const referenceCount=starts.filter(row=>row.source_ref).map(row=>c.store.resolve(row.source_ref).payload.content.qualification?.fixed_control?.count)
    .find(Number.isSafeInteger);
  if (referenceCount===undefined) return null;
  const reservations=new Map(records(c,'engine_qualification_reserved').filter(inStudy)
    .map(row=>[row.job.job_id,row]));
  const released=new Map(records(c,'engine_qualification_released').filter(row=>inCase(row) &&
    reservations.get(row.job_id)?.enrollment===row.enrollment).map(row=>[row.job_id,row]));
  const delivered=records(c,'engine_qualification_delivery').filter(row=>inCase(row) &&
    reservations.get(row.job_id)?.enrollment===row.enrollment);
  const observed=delivered.findLast(row=>row.delivery.report_sha256===request.report_sha256);
  const outstanding=observed && !released.has(observed.job_id) ? reservations.get(observed.job_id)?.performance_stage : null;
  const releasedCount=stage=>[...released.keys()].filter(id=>reservations.get(id).performance_stage===stage).length;
  const reference=releasedCount('reference'), stock=releasedCount('stock');
  const phase=start.performance_phase??'search';
  const transfer=records(c,'qualification_study_scope_transferred').findLast(row=>row.factory_id===c.factoryId &&
    row.budget_id===budget.id && row.successor.id===scope.id && row.successor.case_id===scope.case_id &&
    row.successor.enrollment_sha256===scope.enrollment_sha256);
  const predecessor=factorySelection?.current_enrollment===scope.enrollment_sha256 &&
    factorySelection.source_enrollment===transfer?.previous.enrollment_sha256 ? factorySelection.source_enrollment : null;
  const confirmed=phase==='confirmation'?activeConfirmation(c,{transfer,scope,budget,reservations,released,delivered,confirmationFile,allowedActions:evidence.qualification.eligible_actions??[]}):null;
  const ranker=transfer && !confirmed && start.prediction_policy?.policy ? start.prediction_policy : null;
  const control=transfer?.followthrough && reservations.get(transfer.followthrough.control_job_id);
  const q4Pack=control?.fixed_control && released.has(control.job.job_id) ? control.job.subject.model_sha256 : null;
  const measuredPack=factorySelection?.measurement_pack;
  const optimization=start.performance_optimization;
  const continuation=optimization?.continuation;
  const optimizationLimit=(optimization?.max_jobs??0)+(continuation?.previous_jobs??0);
  const optimizationEvidence=optimization && c.store.resolve(start.source_ref).payload.content.qualification?.optimization_evidence;
  const baseline=optimizationEvidence?.baseline;
  const availability=optimization && optimizationChoices(c,{case_id:scope.case_id,model_sha256:optimization.model_sha256,
    enrollment:scope.enrollment_sha256,reservations:[...reservations.values()],released:[...released.values()],
    initialUnseen:optimizationEvidence?.unseen_menu_rows,allowRepeat:!continuation});
  const confirmedQ2=optimization && transfer?.phase==='optimization' ?
    [...released.values()].flatMap(row=>{
      const original=reservations.get(row.job_id), proof=original.confirmation;
      if (row.enrollment!==optimization.source_confirmation_enrollment_sha256 || !proof ||
          original.job.subject.model_sha256!==optimization.model_sha256 || row.uc6?.result!=='passed') return [];
      const trial=released.get(proof.source_job_id);
      return [{arm:proof.arm,choices:proof.choices,report_sha256:row.observation.receipt_digest,
        uc6_sha256:row.uc6.junit_sha256,tok_s:row.observation.speed,parity:row.observation.parity,
        first_seen_tok_s:row.first_seen_tok_s??null,prior_search_report_sha256:proof.source_report_sha256,
        prior_search_tok_s:trial?.observation.parity?trial.observation.speed:null}];
    }):[];

  const stage=(controls,stockWaves)=>controls<referenceCount?'reference':stockWaves<cap.default_waves?'stock':phase;
  const currentStage=stage(reference,stock);
  const nextStage=stage(reference+Number(outstanding==='reference'),stock+Number(outstanding==='stock'));
  const spent=phase=>[...reservations.values()].filter(row=>(row.performance_phase??'search')===phase).length;
  const remaining=(limit,count)=>Math.max(0,limit-count);
  const fetched=records(c,'engine_qualification_evidence_retrieved').findLast(row=>inCase(row) &&
    (row.enrollment===scope.enrollment_sha256 || row.enrollment===predecessor) &&
    row.report_sha256===request.report_sha256 && row.status==='verified');
  const retrieved=fetched && c.store.resolve(fetched.result_ref).payload.content;
  const authorAttempts=nextStage==='search' ? studyPredictionAttempts(c,scope.id,scope.case_id).length : null;
  return {
    ...(authorAttempts!==null && {prediction_author:{attempts_used:authorAttempts,
      attempts_remaining:remaining(studyPredictionAuthorLimit,authorAttempts),
      condition:'A further attempt requires a new comparable released measurement.'}}),
    stage:currentStage,next_stage_after_current_report:nextStage,
    ...(ranker && {active_ranker:{...ranker,approval_subject:transfer.approval_subject,
      guidance:'This approved policy is already active for new measurements. Its qualified challenger, incumbent and fallback belong to the same admitted trial. Judge them from comparable released outcomes. A further author request requires new evidence and its own approval.'}}),
    ...(confirmed && {active_confirmation:confirmed}),
    ...(!confirmed && transfer?.followthrough && {authorized_confirmation:{...transfer.followthrough,
      ...(q4Pack && {q4_control_pack_sha256:q4Pack}),
      ...(q4Pack && measuredPack && {current_report_same_pack:measuredPack.sha256===q4Pack}),
      guidance:'The search ranker can select any eligible pack. Q4 confirmation requires a distinct passing result on the fixed Q4 pack that was actually selected by the approved generated predictor.'}}),
    ...(predecessor && {previous_release:{enrollment:predecessor,report_sha256:request.report_sha256,
      uc6_sha256:evidence.qualification.successor_release.uc6_sha256,
      guidance:'This completed release initializes the new enrollment. Its selection and measurements came from the predecessor policy.'}}),
    ...(outstanding && {current_report:{status:'native report available, awaiting its post-report proposal and live UC6',
      stage:outstanding,request_id:observed.delivery.request_id}}),
    reference:{uc6_released:reference,required:referenceCount},
    stock:{uc6_released:stock,required:cap.default_waves},
    physical_jobs_remaining:{total:remaining(cap.max_lab_jobs+optimizationLimit,reservations.size),
      search:remaining(cap.search_job_limit,spent('search')),confirmation:remaining(cap.confirmation_jobs,spent('confirmation')),
      ...(start.performance_optimization && {optimization:remaining(optimizationLimit,spent('optimization'))})},
    ...(start.performance_optimization && {q2_optimization:{model_sha256:start.performance_optimization.model_sha256,
      confirmed_enrollment_sha256:start.performance_optimization.source_confirmation_enrollment_sha256,
      ...(continuation && {runtime_axes:continuation.axes,standard_lab_threshold_exclusive:continuation.target_tok_s}),
      fresh_native_choices:availability.fresh,eligible_target_repeats:availability.repeatJobIds.length,
      confirmed_observations:confirmedQ2,...(baseline && {baseline:{
        receipt:baseline.receipt,report_sha256:baseline.report_sha256,uc6_sha256:baseline.uc6_sha256,
        gpu_uuid:baseline.gpu_uuid,timing:baseline.timing,workloads_sha256:baseline.workloads_sha256,
        choices:baseline.choices,client_tok_s:baseline.client_tok_s,peak_vram_mib:baseline.peak_vram_mib,
        cpu:baseline.cpu?{status:baseline.cpu.status,method:baseline.cpu.method,sample_count:baseline.cpu.sample_count,
          hotspots:baseline.cpu.hotspots?.slice(0,3)}:null,
        cuda:baseline.cuda?{status:baseline.cuda.status,workload_id:baseline.cuda.workload_id,
          trace_sha256:baseline.cuda.trace_sha256,top_ops:baseline.cuda.top_ops?.slice(0,3)}:null,
      }})}}),
    eligible_actions_for_this_turn:availability
      ? optimizationMeasurementActions(evidence.qualification.eligible_actions??[],availability)
      : evidence.qualification.eligible_actions??[],
    decision:confirmed?.guidance??(availability?.fresh===0 && !availability.repeatJobIds.length
      ? 'No untried native Q2 choice or qualifying repeat remains. Use a specific enrolled source, capability or evidence action if it can support a new authorized measurement.'
      : continuation
        ? 'Evaluate the new Q2 runtime options using the existing approved ranker. A correct, stable result above the threshold goes directly to the paired Lab. New builds or capabilities require activation.'
        : actionMeaning[nextStage]),
    current_report_qa:qaForReport(c,request),
    current_report_retrieval:retrieved?{status:'verified',
      sha256:fetched.result_ref.sha256,client_timing_verified:retrieved.timing?.verified===true,
      synchronized_trace_available:retrieved.profiles?.synchronized_normal_code_gen_trace?.available===true,
      guidance:'Use the completed digest-pinned retrieval. Ask a distinct owner or research question only if missing evidence could change the decision.'}
      :{status:'no verified native attachment retrieval for this exact report',
        guidance:'Retrieve only when a concrete missing attachment or boundary could change this decision.'},
  };
}
