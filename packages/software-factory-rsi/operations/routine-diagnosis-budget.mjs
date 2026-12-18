const crop=(value,length)=>typeof value==='string'?value.slice(0,length):value;

function compactTable(table,columns,keep=()=>true) {
  if (!table?.columns || !Array.isArray(table.rows)) return table;
  const indices=columns.map(key=>table.columns.indexOf(key));
  return {columns,rows:table.rows.filter(keep).map(row=>indices.map(index=>row[index]??null))};
}

function reportEvidence(entry) {
  if (entry.artifact_type!=='rsi_engine_observation' || !entry.content) return entry;
  const {content}=entry;
  const {results,checks,qualification,report_sha256,outcome,verdict,missing_input,not_run}=content;
  const metricIndex=results?.columns?.indexOf('metric');
  const important=row=>/decode_tokens_per_second|ttft|first.seen|parity/i.test(row[metricIndex]??'');
  const essential=results?.rows?.some(important)?important:undefined;
  const checkIndex=checks?.columns?.indexOf('verdict');
  return {...entry,content:{report_sha256,outcome,verdict,missing_input,not_run,
    results:compactTable(results,['pointer','metric','value','unit','workload'],essential),
    checks:compactTable(checks,['pointer','check','verdict'],row=>row[checkIndex]!=='pass'),
    qualification:qualification && {
      objective:qualification.objective,open_question:qualification.open_question,
      samples_sha256:qualification.samples_sha256,workloads_sha256:qualification.workloads_sha256,
    }}};
}

function selectionEvidence(selection) {
  if (!selection) return selection;
  const {current_measurement,measurement_pack,ranking_diagnostics,selection_ref,measurement_ref,
    decision_sha256,comparison_sha256,source_enrollment,current_enrollment,wave,physical_wave,
    read_paths,menu_columns,menu,menu_complete,history,history_complete,history_count,candidate_count}=selection;
  const menuTable=menu?.map(row=>[row[0],...Object.values(row[2]??{}),row[4],row[6],row[7],row[8],row[9]]);
  const axes=Object.keys(menu?.[0]?.[2]??{});
  const sharedAxes=axes.length && menu.every(row=>Object.keys(row[2]??{}).join()===axes.join());
  return {current_measurement,measurement_pack,ranking_diagnostics,selection_ref,measurement_ref,
    decision_sha256,comparison_sha256,source_enrollment,current_enrollment,wave,physical_wave,read_paths,
    candidate_count,menu_complete,menu_columns:sharedAxes?
      ['index',...axes,'native_forecast_tok_s','native_selected','selected','forecast_tok_s','acquisition']:menu_columns,
    menu:sharedAxes?menuTable:menu,history_count,history_complete:false,
    history_excerpt_count:Math.min(history?.length??0,2),
    history:history?.slice(-2).map(row=>[row.tok_s,row.parity,row.receipt_sha256]),
    history_columns:['tok_s','parity','receipt_sha256'],
    ...(history_complete && {history_basis:'Complete chronological history is linked at selection_ref, /history_pages.'})};
}

function trimSchema(value) {
  if (Array.isArray(value)) return value.map(trimSchema);
  if (!value || typeof value!=='object') return value;
  return Object.fromEntries(Object.entries(value).filter(([key])=>key!=='description').map(([key,item])=>[
    key,key==='action_meanings'?Object.fromEntries(Object.entries(item).map(([action,meaning])=>
      [action,crop(meaning,110)])):trimSchema(item),
  ]));
}

export function routineDecisionWithinAllowance(prompt,remainingTokens,{fitsPrompt=()=>true,headroom=16384}={}) {
  const measure=input=>Math.max(Buffer.byteLength(input)+headroom,Buffer.byteLength(JSON.stringify(input))+2048);
  const ordinary=JSON.stringify(prompt), ordinaryEstimate=measure(ordinary);
  if (ordinaryEstimate<=remainingTokens) return {input:ordinary,estimate:ordinaryEstimate};

  const study=prompt.performance_study;
  const compact={
    case_id:prompt.case_id,
    task:'Use the verified result, frozen selection and active study to choose one allowed next action. Set observation_pointer to one exact enum literal. Put citations, digests and prose in change or evaluation. Distinguish measurement, forecast and hypothesis. If an unresolved question could change the decision, use retrieve_evidence with an available owner or request native evidence. Linked records remain readable on investigation. No activation or dispatch.',
    engine_proposal_schema:trimSchema(prompt.engine_proposal_schema),
    qa_available:prompt.qa_available,lab_qa_available:prompt.lab_qa_available,
    evidence:prompt.evidence?.map(reportEvidence),
    performance_study:study && {
      stage:study.stage,next_stage_after_current_report:study.next_stage_after_current_report,
      active_ranker:study.active_ranker && {
        policy:study.active_ranker.policy,methods:study.active_ranker.methods,
        incumbent_method:study.active_ranker.incumbent_method,candidate_revision:study.active_ranker.candidate_revision,
        approval_subject:study.active_ranker.approval_subject,
      },
      authorized_confirmation:study.authorized_confirmation,active_confirmation:study.active_confirmation,
      q2_optimization:study.q2_optimization,
      previous_release:study.previous_release,current_report:study.current_report,
      current_report_qa:study.current_report_qa,
      physical_jobs_remaining:study.physical_jobs_remaining,
      eligible_actions_for_this_turn:study.eligible_actions_for_this_turn,
    },
    factory_selection:selectionEvidence(prompt.factory_selection),
    case_summary:{still_open:prompt.case_summary?.still_open,proven:prompt.case_summary?.proven?.map(
      ({kind,receipt,open})=>({kind,receipt,open}))},
    scoped_qa:prompt.scoped_qa?.map(row=>({...row,question:crop(row.question,220),answer:crop(row.answer,480)})),
    case_thread:prompt.case_thread?.map(({role,ref})=>({role,ref})),
    prior_engine_proposals:prompt.prior_engine_proposals?.map(({ref,report_sha256,action})=>({ref,report_sha256,action})),
    evidence_refs:prompt.evidence_refs,
    source_owner_query:prompt.source_owner_query,
    selector_retrieval:prompt.selector_retrieval && {
      source_ref:prompt.selector_retrieval.source_ref,source_fingerprints:prompt.selector_retrieval.source_fingerprints,
      predicate:prompt.selector_retrieval.predicate,full_source_pointer:prompt.selector_retrieval.full_source_pointer,
      training_pointer:prompt.selector_retrieval.training_pointer,
    },
    native_retrieval:prompt.native_retrieval && {
      report_sha256:prompt.native_retrieval.report_sha256,sources:prompt.native_retrieval.sources,
      citations:prompt.native_retrieval.citations,quality:prompt.native_retrieval.quality,
      timing_verified:prompt.native_retrieval.timing?.verified,
    },
    public_references:prompt.corpus?.public_references,
    settled_research:prompt.settled_research,
    strategy_correction:prompt.strategy_correction,
  };
  const fit=value=>{
    const input=JSON.stringify(value),estimate=measure(input);
    return fitsPrompt(input) && estimate<=remainingTokens ? {input,estimate,compacted:true} : null;
  };
  const first=fit(compact);
  if (first) return first;

  // The final fallback retains exact selections, measurements, thresholds and
  // provenance. The full option panel and chronology remain on their receipt.
  const schema=compact.engine_proposal_schema;
  const strategy=schema?.properties?.strategy?.properties;
  compact.engine_proposal_schema={
    required:schema?.required,observation_pointer:schema?.properties?.observation_pointer,
    strategy_required:schema?.properties?.strategy?.required,
    actions:strategy?.action?.enum,inquiry:strategy?.inquiry,source_query:strategy?.source_query,
    action_meanings:schema?.action_meanings,
    optional_fields:'factory_axes, cc_request, and action-specific strategy fields. Use source_query without edits for an observed CUDA op and shape. Use source alone for default pinned discovery. Research covers untargeted public references.',
  };
  const f=compact.factory_selection;
  if (f) {
    const nativeIndex=f.menu_columns?.indexOf('native_selected'), selectedIndex=f.menu_columns?.indexOf('selected');
    f.menu=f.menu?.filter(row=>row[nativeIndex] || row[selectedIndex]);
    f.menu_complete=false;
    delete f.history;
    delete f.history_columns;
    delete f.history_excerpt_count;
  }
  if (compact.performance_study) {
    delete compact.performance_study.eligible_actions_for_this_turn;
    if (compact.performance_study.authorized_confirmation) {
      const {guidance,...rule}=compact.performance_study.authorized_confirmation;
      compact.performance_study.authorized_confirmation=rule;
    }
  }
  compact.case_thread=compact.case_thread?.map(({ref})=>ref.sha256);
  compact.prior_engine_proposals=compact.prior_engine_proposals?.map(({ref})=>ref.sha256);
  compact.case_summary.proven=compact.case_summary.proven?.flatMap(({receipt})=>Object.values(receipt??{}));
  compact.scoped_qa=compact.scoped_qa?.map(row=>({
    owner:row.owner,scope:row.scope,current_report:row.current_report,report_sha256:row.report_sha256,
    receipt:row.receipt.sha256,question:crop(row.question,100),answer:crop(row.answer,row.current_report?360:160),
  }));
  const second=fit(compact);
  if (second) return second;

  // Use the aggregate with exact pointers when even the selected rows and
  // workload breakdown would exceed the same bounded reservation.
  compact.evidence=compact.evidence?.map(entry=>{
    if (entry.artifact_type!=='rsi_engine_observation' || !entry.content) return {artifact_type:entry.artifact_type,evidence_ref:entry.evidence_ref.sha256};
    const {results,report_sha256,outcome,missing_input,checks,not_run,qualification}=entry.content;
    const workload=results?.columns?.indexOf('workload');
    const aggregates=results?.rows?.filter(row=>!row[workload] || row[workload]==='aggregate')??[];
    return {evidence_ref:entry.evidence_ref.sha256,report_sha256,outcome,missing_input,checks,not_run,
      open_question:qualification?.open_question,
      results:results && {...results,rows:aggregates.length?aggregates:results.rows.slice(0,1)}};
  });
  if (f?.ranking_diagnostics) {
    const {policy,rule,reason,policy_errors,folds,calculation_from_recorded_folds}=f.ranking_diagnostics;
    f.ranking_diagnostics={policy,rule,reason,policy_errors,folds,calculation_from_recorded_folds};
    f.selection_ref=f.selection_ref.sha256;
    f.measurement_ref=f.measurement_ref.sha256;
    delete f.history_basis;
  }
  compact.evidence_refs=compact.evidence_refs?.map(ref=>ref.sha256);
  return fit(compact);
}

export function settledCorrectionResearch(c,request) {
  const original=request.strategy_correction?.original_key;
  if (!original) return [];
  const rows=c.store.db.prepare("SELECT payload FROM events WHERE type='orchestration_diagnosis_lookup' "+
    "AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.case_id')=? "+
    "AND json_extract(payload,'$.key')=? ORDER BY seq").all(c.factoryId,request.case_id,original);
  const evidence=rows.map(({payload})=>{
    const {ref}=JSON.parse(payload),record=c.buildContext('orchestrator',[ref])[0];
    if (record.factory_id!==c.factoryId || record.payload.artifact_type!=='rsi_diagnosis_lookup')
      throw Error('Settled research receipt is outside the correction scope');
    const {name,query,data}=record.payload.content;
    if (!['search_web','search_corpus','search_rsi_memory','read_case_evidence','ask_orchestrator'].includes(name)) return null;
    const findings=Array.isArray(data.results)?data.results.map(result=>({
      title:crop(result.title,180),url:result.url,snippet:crop(result.snippet??result.description,300),
    })):undefined;
    return {ref,name,query,status:data.status,reason:crop(data.error??data.reason,300),findings,
      observations:!findings?crop(JSON.stringify(data.entries??data.findings??data.value??data.history??null),1200):undefined};
  }).filter(Boolean);
  let memoryRef=request.strategy_correction.engine_memory_ref;
  if (!memoryRef && request.key) {
    const row=c.store.db.prepare("SELECT payload FROM events WHERE id=? AND type='engine_qualification_correction_memory'")
      .get('engine-correction-memory/'+request.key);
    if (row) {
      const attached=JSON.parse(row.payload);
      const source=c.buildContext('orchestrator',[request.source_ref])[0];
      if (attached.factory_id!==c.factoryId || attached.case_id!==request.case_id ||
          attached.report_sha256!==request.report_sha256 || attached.original_key!==original ||
          attached.correction_key!==request.key || source.factory_id!==c.factoryId ||
          source.payload.content.qualification?.enrollment!==attached.enrollment)
        throw Error('Engine memory attachment differs from the pending correction');
      memoryRef=attached.engine_memory_ref;
    }
  }
  if (memoryRef) {
    const memory=c.buildContext('orchestrator',[memoryRef])[0],data=memory.payload.content;
    if (memory.factory_id!==c.factoryId || memory.payload.artifact_type!=='rsi_engine_case_memory' ||
        data.status!=='verified_engine_case_history' || data.case_id!==request.case_id ||
        data.report_sha256!==request.report_sha256 ||
        !memory.refs.some(ref=>evidence.some(row=>row.name==='search_rsi_memory' && row.status==='target_unknown' &&
          row.ref.sha256===ref.sha256 && row.ref.id===ref.id)))
      throw Error('Authenticated engine memory is outside the settled correction scope');
    evidence.push({ref:memoryRef,name:'engine_case_memory',status:data.status,
      scope:data.comparison_scope,physical_count:data.physical_count,
      columns:['wave','pack_format','pack_sha256','policy','tok_s','parity','forecast_tok_s','forecast_minus_actual_tok_s','report_sha256'],
      observations:data.history.map(row=>[row.wave,row.pack_format,row.pack_sha256,row.policy?.method??null,
        row.tok_s,row.parity,row.forecast_tok_s,row.forecast_minus_actual_tok_s,row.report_sha256])});
  }
  return evidence;
}
