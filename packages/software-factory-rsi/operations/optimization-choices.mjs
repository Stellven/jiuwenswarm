// Distinguish the approved native menu from physical slots and a target repeat.
export function standardLabCandidate(route,released) {
  const continuation=route.performance_optimization?.continuation;
  if (!continuation) return null;
  return released.find(row=>row.uc6?.result==='passed' && row.observation?.status==='measured' &&
    row.observation.parity===true && Number.isFinite(row.observation.speed) &&
    row.observation.speed>continuation.target_tok_s)??null;
}

export function optimizationChoices(c,{case_id,model_sha256,enrollment,reservations,released,
    initialUnseen,startingCandidateIds=[],allowRepeat=true}) {
  const planned=reservations.filter(row=>row.enrollment===enrollment && row.performance_phase==='optimization');
  const tried=new Set([...startingCandidateIds,...reservations.map(row=>row.job.matrix.candidate_id)]);
  const repeated=new Set(planned.map(row=>row.confirmation?.source_job_id));
  const repeatJobIds=allowRepeat ? planned.flatMap(row=>{
    const release=released.find(item=>item.job_id===row.job.job_id && item.enrollment===enrollment);
    return row.case_id===case_id && row.job.subject.model_sha256===model_sha256 &&
      !row.confirmation && !repeated.has(row.job.job_id) && release?.uc6?.result==='passed' &&
      release.observation.parity && release.observation.speed>=1000 ? [row.job.job_id] : [];
  }) : [];
  for (const row of planned.toReversed()) {
    if (row.confirmation) continue;
    const record=c.store.resolve(row.selection_ref);
    const native=record.payload.content, decision=native.cdr_report?.prediction;
    if (row.case_id!==case_id || record.factory_id!==c.factoryId || record.payload.artifact_type!=='rsi_matrix_selection' ||
        native.verification?.done!==true || decision?.decision_digest!==row.job.matrix.decision_sha256 ||
        !decision.selected_candidate_ids?.includes(row.job.matrix.candidate_id) || !Array.isArray(decision.boundary?.menu))
      throw Error('Optimization menu does not match its verified Factory decision');
    const rows=freshOptimizationRows(decision.boundary.menu,tried,model_sha256);
    return {fresh:rows.length,rows,repeatJobIds,selection_ref:row.selection_ref};
  }
  return {fresh:Number.isSafeInteger(initialUnseen)?initialUnseen:null,rows:null,repeatJobIds};
}

export function freshOptimizationRows(menu,tried,model_sha256) {
  const rows=new Map();
  for (const row of menu) {
    if (!row.sealed_options?.some(option=>option.dimension==='D' && option.identity?.pack_sha256===model_sha256))
      throw Error('Optimization Factory menu contains a different physical data pack');
    if (row.anchor===false && !tried.has(row.candidate.id)) rows.set(row.candidate.id,row);
  }
  return [...rows.values()];
}

export function optimizationMeasurementActions(actions,availability) {
  return actions.filter(action=>(
    (action!=='predict' || availability.fresh!==0 || availability.repeatJobIds.length>0) &&
    (action!=='profile' || availability.fresh!==0)
  ));
}
