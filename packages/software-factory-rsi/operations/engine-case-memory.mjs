import {digest} from '../rsi/records/index.js';
import {factorySelectionEvidence} from './factory-selection-evidence.mjs';

const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const same=(a,b)=>a!=null && b!=null && digest(a)===digest(b);
const events=(c,type)=>c.store.events({type}).map(row=>row.payload);
const refList=refs=>[...new Map(refs.filter(Boolean).map(ref=>[ref.sha256,ref])).values()];
const read=(c,id,type)=>{
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=? AND type=?').get(id,type);
  return row && JSON.parse(row.payload);
};

function caseEnrollments(c,request,enrollment) {
  const allowed=new Set([enrollment]), budget=c.status().budget, scope=budget?.study_scope;
  if (!scope) return allowed;
  if (scope.case_id!==request.case_id || scope.enrollment_sha256!==enrollment) return null;
  for (const move of events(c,'qualification_study_scope_transferred').reverse()) {
    if (move.factory_id===c.factoryId && move.budget_id===budget.id &&
        move.previous?.id===scope.id && move.successor?.id===scope.id &&
        move.previous.case_id===request.case_id && move.successor.case_id===request.case_id &&
        allowed.has(move.successor.enrollment_sha256))
      allowed.add(move.previous.enrollment_sha256);
  }
  return allowed;
}

function physicalObservation(c,release) {
  const pointer=read(c,'matrix-lab-job/'+release.job_id,'engine_matrix_reservation');
  const reserved=pointer?.factory_id===c.factoryId && read(c,pointer.key,'engine_qualification_reserved');
  const delivered=read(c,'matrix-delivered/'+release.job_id,'engine_qualification_delivery');
  const observation=release.observation;
  if (!reserved || !delivered || [reserved,delivered].some(row=>row.factory_id!==c.factoryId ||
      row.case_id!==release.case_id || row.enrollment!==release.enrollment) ||
      reserved.job.job_id!==release.job_id || delivered.job_id!==release.job_id ||
      !same(reserved.selection_ref,release.selection_ref) || !same(reserved.candidate,observation?.candidate) ||
      reserved.comparison_digest!==observation?.comparison_digest || release.uc6?.result!=='passed' ||
      !sha(release.uc6.junit_sha256) || observation?.status!=='measured' || !Number.isFinite(observation.speed) ||
      delivered.speed!==observation.speed || delivered.parity!==observation.parity ||
      delivered.delivery.report_sha256!==observation.receipt_digest || delivered.delivery.request_id!==release.request_id)
    return null;
  const record=c.store.resolve(reserved.selection_ref), response=c.store.resolve(delivered.response_ref);
  if (record.factory_id!==c.factoryId || record.payload.artifact_type!=='rsi_matrix_selection' ||
      response.factory_id!==c.factoryId || response.payload.artifact_type!=='rsi_engine_experiment_receipt' ||
      !response.refs.some(ref=>same(ref,reserved.selection_ref)) ||
      !same(response.payload.content.request,reserved.job) || !same(response.payload.content.managed,delivered.delivery) ||
      digest(response.payload.content.report_json)!==response.payload.content.report_sha256) return null;
  const {job}=reserved, decision=record.payload.content.cdr_report?.prediction, id=job.matrix.candidate_id;
  const menu=decision?.decision_digest===job.matrix.decision_sha256 &&
    decision.selected_candidate_ids?.includes(id) && decision.boundary?.menu.find(row=>
      !row.anchor && row.candidate.id===id && row.candidate.digest===job.matrix.candidate_sha256 &&
      same(row.choices,job.matrix.choices));
  const report=JSON.parse(response.payload.content.report_json);
  if (report.tok_s!==observation.speed || report.model_sha256!==job.subject.model_sha256 ||
      (report.parity===true && report.stable===true)!==observation.parity)
    return null;
  const method=menu?decision.strategy?.policy:null;
  const prediction=method?.method==='stock'?menu.native_forecast_tok_s:decision?.scores?.[id]?.forecast_tok_s;
  const estimate=method && Number.isFinite(prediction) && prediction>0?prediction:null;
  const pack=menu?menu.sealed_options?.find(option=>option.dimension==='D' &&
    option.identity?.pack_sha256===job.subject.model_sha256):null;
  return {wave:job.matrix.wave,report_sha256:observation.receipt_digest,request_id:release.request_id,
    choices:job.matrix.choices,pack_sha256:job.subject.model_sha256,pack_format:pack?.identity?.format??null,
    comparison_sha256:observation.comparison_digest,policy:method??null,tok_s:observation.speed,parity:observation.parity,
    forecast_tok_s:estimate,forecast_minus_actual_tok_s:observation.parity && estimate!==null?estimate-observation.speed:null,
    kind:reserved.fixed_control?'fixed_reference':reserved.confirmation?'confirmation':
      reserved.native_counterfactual?'native_counterfactual':'selected_physical_measurement',
    uc6_sha256:release.uc6.junit_sha256,selection_ref:reserved.selection_ref,measurement_ref:delivered.response_ref};
}

function priorAttempts(c,caseId,allowed,eligibleReports) {
  const proposals=events(c,'engine_improvement_proposed').filter(row=>row.factory_id===c.factoryId &&
    row.case_id===caseId && eligibleReports.has(row.report_sha256) && row.ref && row.evidence_ref).filter(row=>{
      const source=c.store.resolve(row.evidence_ref), advice=c.store.resolve(row.ref);
      return source.factory_id===c.factoryId && advice.factory_id===c.factoryId &&
        source.payload.artifact_type==='rsi_engine_observation' && advice.payload.artifact_type==='rsi_diagnosis_advisory' &&
        source.payload.content.report_sha256===row.report_sha256 &&
        allowed.has(source.payload.content.qualification?.enrollment) && same(advice.payload.content.improvement,row.proposal);
    });
  const selected=proposals.filter(row=>row.proposal.strategy?.action==='prediction_cc').slice(-3);
  const recent=proposals.filter(row=>['predict','profile','source'].includes(row.proposal.strategy?.action)).at(-1);
  return selected.concat(recent??[]).map(row=>{
    const result=events(c,'rsi_capability_result').findLast(item=>{
      if (item.factory_id!==c.factoryId || item.case_id!==caseId ||
          item.action!==row.proposal.strategy.action || !item.ref) return false;
      const content=c.store.resolve(item.ref), requestRef=content.refs[0];
      const request=requestRef && c.store.resolve(requestRef);
      return request?.factory_id===c.factoryId && request.payload.artifact_type==='rsi_capability_requested' &&
        same(request.payload.content.proposal_ref,row.ref);
    });
    return {action:row.proposal.strategy.action,report_sha256:row.report_sha256,proposal_ref:row.ref,
      ...(result && {qualification_ref:result.ref,status:result.result.status,
        candidate_revision:result.result.candidate?.revision,developmental_comparison:result.result.comparison?.action})};
  });
}

// Case history is journal-derived and scoped by the immutable request. The query
// can choose a projection, but it never supplies a case identity or a release.
export function engineCaseMemory(c,request,{caseId=request.case_id}={}) {
  if (!sha(caseId) || caseId!==request.case_id || request.factory_id!==c.factoryId ||
      request.trigger!=='engine_improvement' || !sha(request.report_sha256) || !request.source_ref) return null;
  if (!events(c,'engine_improvement_requested').some(row=>row.factory_id===c.factoryId &&
      row.case_id===caseId && row.key===request.key && row.report_sha256===request.report_sha256 &&
      same(row.source_ref,request.source_ref))) return null;
  const source=c.store.resolve(request.source_ref), evidence=source.payload.content;
  if (source.factory_id!==c.factoryId || source.payload.artifact_type!=='rsi_engine_observation' ||
      evidence.report_sha256!==request.report_sha256 || !sha(evidence.qualification?.enrollment)) return null;
  const selection=factorySelectionEvidence(c,{...evidence,case_id:caseId});
  if (!selection || !Number.isSafeInteger(selection.physical_wave)) return null;
  const allowed=caseEnrollments(c,request,evidence.qualification.enrollment);
  if (!allowed) return null;
  const all=events(c,'engine_qualification_released').filter(row=>row.factory_id===c.factoryId &&
    row.case_id===caseId && allowed.has(row.enrollment) && Number.isSafeInteger(row.physical_wave??row.number) &&
    (row.physical_wave??row.number)<=selection.physical_wave).map(row=>physicalObservation(c,row))
    .filter(row=>row && row.wave<=selection.physical_wave).sort((a,b)=>a.wave-b.wave);
  const reports=new Set([...all.map(row=>row.report_sha256),request.report_sha256]);
  const attempts=priorAttempts(c,caseId,allowed,reports);
  const replay=selection.ranking_diagnostics;
  if (!all.length && !attempts.length && !replay?.folds.length) return null;
  const exactPack=selection.measurement_pack?.sha256;
  const samePack=all.filter(row=>row.pack_sha256===exactPack).slice(-4);
  const others=all.filter(row=>row.pack_sha256!==exactPack).slice(-3);
  const history=[...samePack,...others].sort((a,b)=>a.wave-b.wave);
  const existing=new Set(history.map(row=>row.pack_sha256));
  const data={status:'verified_engine_case_history',case_id:caseId,report_sha256:request.report_sha256,
    comparison_scope:'forecast_minus_actual_tok_s is a signed residual for the exact recorded policy and physical pack. No cross-pack average is computed.',
    physical_count:all.length,returned_by_pack:[...existing].map(pack_sha256=>({pack_sha256,
      waves:history.filter(row=>row.pack_sha256===pack_sha256).map(row=>row.wave)})),
    history,attempts,
    ...(replay && {chronological_replay:{decision_sha256:selection.decision_sha256,selection_ref:selection.selection_ref,
      policy:replay.policy,approved_policies:replay.approved_policies,rule:replay.rule,passing_count:replay.passing_count,
      policy_errors:replay.policy_errors,folds:replay.folds,
      scope:'Frozen prediction replay on prior receipts. Physical observations are listed separately.'}})};
  return {data,refs:refList([request.source_ref,selection.selection_ref,selection.measurement_ref,
    ...history.flatMap(row=>[row.selection_ref,row.measurement_ref]),
    ...attempts.flatMap(row=>[row.proposal_ref,row.qualification_ref])])};
}

export function settledEngineMemoryLookup(c,request,lookup) {
  const original=request.strategy_correction?.original_key;
  if (!original || lookup.payload.artifact_type!=='rsi_diagnosis_lookup' ||
      lookup.factory_id!==c.factoryId || lookup.payload.content.name!=='search_rsi_memory' ||
      lookup.payload.content.data?.status!=='target_unknown') return null;
  const earlier=events(c,'engine_improvement_requested').findLast(row=>row.key===original &&
    row.factory_id===c.factoryId && row.case_id===request.case_id && row.report_sha256===request.report_sha256 &&
    lookup.refs.some(ref=>same(ref,row.source_ref)));
  return earlier?engineCaseMemory(c,earlier):null;
}

export function engineMemoryBrief(data) {
  return {status:data.status,case_id:data.case_id,report_sha256:data.report_sha256,
    entries:data.history.map(row=>({wave:row.wave,pack:row.pack_format??row.choices.data??null,pack_sha256:row.pack_sha256,
      runtime:row.choices.runtime??null,policy:row.policy?.method??null,tok_s:row.tok_s,parity:row.parity,
      forecast_tok_s:row.forecast_tok_s,forecast_minus_actual_tok_s:row.forecast_minus_actual_tok_s,
      report_sha256:row.report_sha256})),attempts:data.attempts.map(row=>({action:row.action,status:row.status,
        candidate_revision:row.candidate_revision,developmental_comparison:row.developmental_comparison,
        proposal_sha256:row.proposal_ref.sha256,qualification_sha256:row.qualification_ref?.sha256})),
    physical_count:data.physical_count,chronological_replay:data.chronological_replay,
    comparison_scope:data.comparison_scope};
}
