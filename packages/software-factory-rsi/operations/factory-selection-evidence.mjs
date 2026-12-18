import {digest} from '../rsi/records/index.js';

const hash=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const same=(a,b)=>a!=null && b!=null && digest(a)===digest(b);
const read=(c,id,type)=>{
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=? AND type=?').get(id,type);
  return row && JSON.parse(row.payload);
};
const identity=(record,c,caseId,enrollment)=>record?.factory_id===c.factoryId &&
  record.case_id===caseId && record.enrollment===enrollment;
const finite=value=>Number.isFinite(value)?value:null;
const pageSize=4;
const choices=value=>Object.fromEntries(Object.entries(value??{}).slice(0,12)
  .filter(([key,option])=>key.length<=96 && typeof option==='string' && option.length<=128));

function releasedChoices(c,reserved,row) {
  const found=c.store.db.prepare(`SELECT
    r.payload AS release,p.payload AS reservation,d.payload AS delivery
    FROM events r
    JOIN events i ON i.id='matrix-lab-job/'||json_extract(r.payload,'$.job_id') AND i.type='engine_matrix_reservation'
    JOIN events p ON p.id=json_extract(i.payload,'$.key') AND p.type='engine_qualification_reserved'
    JOIN events d ON d.id='matrix-delivered/'||json_extract(r.payload,'$.job_id') AND d.type='engine_qualification_delivery'
    WHERE r.type='engine_qualification_released' AND json_extract(r.payload,'$.factory_id')=?
      AND json_extract(r.payload,'$.case_id')=? AND json_extract(r.payload,'$.observation.receipt_digest')=?
    ORDER BY r.seq DESC LIMIT 2`).all(c.factoryId,reserved.case_id,row.receipt_digest);
  if (found.length!==1) return null;
  const {release,reservation,delivery}=Object.fromEntries(Object.entries(found[0]).map(([key,value])=>[key,JSON.parse(value)]));
  const observation=release.observation;
  if (!identity(reservation,c,reserved.case_id,release.enrollment) ||
      !identity(delivery,c,reserved.case_id,release.enrollment) ||
      (reservation.enrollment!==reserved.enrollment && (!reserved.study_id || reservation.study_id!==reserved.study_id)) ||
      reservation.job.job_id!==release.job_id || delivery.job_id!==release.job_id ||
      observation.comparison_digest!==reserved.comparison_digest || observation.candidate.id!==row.candidate.id ||
      observation.candidate.digest!==row.candidate.digest || observation.speed!==row.speed ||
      observation.parity!==row.parity || delivery.delivery.report_sha256!==row.receipt_digest ||
      delivery.speed!==row.speed || delivery.parity!==row.parity) return null;
  return {job_id:release.job_id,choices:choices(reservation.job.matrix.choices)};
}

function successorSource(c,qualification,{case_id,report_sha256,request_id,jobId}) {
  const successor=qualification.successor_release;
  if (!successor) return null;
  const budget=c.status().budget, scope=budget?.study_scope;
  const start=read(c,'matrix-qualification-start/'+qualification.enrollment,'engine_qualification_started');
  const trusted=start && c.store.resolve(start.source_ref).payload.content.qualification?.successor_release;
  const transfer=c.store.events({type:'qualification_study_scope_transferred'}).map(row=>row.payload)
    .findLast(row=>row.factory_id===c.factoryId && row.budget_id===budget?.id &&
      same(row.successor,scope) && row.previous.enrollment_sha256===successor.previous_enrollment);
  const release=read(c,'matrix-release/'+jobId,'engine_qualification_released');
  if (!transfer || scope.case_id!==case_id || scope.enrollment_sha256!==qualification.enrollment ||
      !identity(start,c,case_id,qualification.enrollment) || !same(trusted,successor) ||
      successor.job_id!==jobId || successor.request_id!==request_id || successor.report_sha256!==report_sha256 ||
      !identity(release,c,case_id,successor.previous_enrollment) || release.job_id!==jobId ||
      release.request_id!==request_id || release.observation.receipt_digest!==report_sha256 ||
      release.uc6?.junit_sha256!==successor.uc6_sha256 || !same(release.selection_ref,successor.selection))
    throw Error('Transferred Factory evidence differs from the approved successor and exact UC6 release');
  return {enrollment:successor.previous_enrollment,wave:release.number,physical_wave:release.physical_wave,
    selection:release.selection_ref,
    current_enrollment:qualification.enrollment};
}

export function factorySelectionEvidence(c,{case_id,report_sha256,task_id,request_id,package_id,release_digest,qualification}) {
  const jobId=/^engine-wave-([a-f0-9]{64})$/.exec(task_id??'')?.[1];
  if (!jobId || !qualification) return null;
  const successor=successorSource(c,qualification,{case_id,report_sha256,request_id,jobId});
  const {enrollment,wave,physical_wave,selection}=successor??qualification;
  if (!hash(enrollment) || !Number.isSafeInteger(wave) || !selection || (!successor && !qualification.receipt)) return null;
  const pointer=read(c,'matrix-lab-job/'+jobId,'engine_matrix_reservation');
  const reserved=pointer?.factory_id===c.factoryId && read(c,pointer.key,'engine_qualification_reserved');
  const returned=read(c,'matrix-delivered/'+jobId,'engine_qualification_delivery');
  const receipt=successor?returned?.response_ref:qualification.receipt;
  const {job}=reserved??{};
  const delivery=returned?.delivery;
  if (!identity(reserved,c,case_id,enrollment) || !identity(returned,c,case_id,enrollment) || !job ||
      job.job_id!==jobId || job.case_id!==case_id || job.factory_id!==c.factoryId ||
      returned.job_id!==jobId || reserved.number!==wave ||
      job.matrix.wave!==(reserved.physical_wave??wave) || (physical_wave!==undefined && physical_wave!==job.matrix.wave) ||
      !same(reserved.selection_ref,selection) || !same(returned.response_ref,receipt) ||
      delivery?.task_id!==task_id || delivery.request_id!==request_id || delivery.package_id!==package_id ||
      delivery.release_digest!==release_digest || delivery.report_sha256!==report_sha256)
    throw Error('Factory menu differs from the requested case and measurement receipt');

  const selectionRecord=c.store.resolve(selection), receiptRecord=c.store.resolve(receipt);
  const result=receiptRecord.payload.content;
  if (selectionRecord.factory_id!==c.factoryId || receiptRecord.factory_id!==c.factoryId ||
      selectionRecord.payload.artifact_type!=='rsi_matrix_selection' ||
      receiptRecord.payload.artifact_type!=='rsi_engine_experiment_receipt' ||
      !receiptRecord.refs.some(ref=>same(ref,selection)) || !same(result?.request,job) ||
      !same(result?.managed,delivery) || digest(result.report_json)!==result.report_sha256)
    throw Error('Factory menu has no matching immutable native measurement');
  const record=selectionRecord.payload.content;
  const scope={selection_ref:selection,measurement_ref:receipt,report_sha256,job_id:jobId,wave,
    physical_wave:job.matrix.wave,source_enrollment:enrollment,...(successor && {current_enrollment:successor.current_enrollment}),
    decision_sha256:job.matrix.decision_sha256,comparison_sha256:reserved.comparison_digest,
    current_measurement:{candidate_id:job.matrix.candidate_id,choices:choices(job.matrix.choices),
      tok_s:returned.speed,parity:returned.parity,report_sha256}};
  const repeatType=['fixed_control','confirmation','native_counterfactual'].find(type=>reserved[type]);
  if (repeatType) {
    const repeated=reserved[repeatType];
    if (!same(record[repeatType],repeated) || repeated.decision_sha256!==job.matrix.decision_sha256)
      throw Error('Repeated Factory selection differs from its sealed decision');
    return {...scope,menu_status:'Repeated selection. This job did not rank a new menu.',
      source_report_sha256:repeated.source_report_sha256??null};
  }

  const decision=record.cdr_report?.prediction, boundary=decision?.boundary;
  if (!record.verification?.done || decision?.decision_digest!==job.matrix.decision_sha256 ||
      boundary?.comparison_digest!==reserved.comparison_digest || boundary?.snapshot?.context?.case_id!==case_id ||
      !Array.isArray(boundary?.menu) || !Array.isArray(boundary.snapshot.observations) ||
      !Array.isArray(boundary.native_selected_ids) || !Array.isArray(decision.selected_candidate_ids) ||
      !decision.selected_candidate_ids.includes(job.matrix.candidate_id) ||
      !boundary.menu.some(row=>!row.anchor && row.candidate.id===job.matrix.candidate_id &&
        row.candidate.digest===job.matrix.candidate_sha256 && same(row.choices,job.matrix.choices)))
    throw Error('Selected Factory candidate differs from its frozen decision boundary');

  // Page the safe fields in original native menu order. Raw option seals, launch
  // environment, and model feature vectors stay in the immutable Factory record.
  const observed=new Map(boundary.snapshot.observations.map(row=>[row.candidate.id,row]));
  const measurements=new Map(boundary.snapshot.observations.map(row=>[row.candidate.id,{
    candidate_id:row.candidate.id,status:row.status,tok_s:finite(row.speed),parity:row.parity??null,
    receipt_sha256:row.receipt_digest,...(releasedChoices(c,reserved,row)??{})}]));
  const measurement=row=>measurements.get(row.candidate.id);
  const pages=Object.create(null), history=Object.create(null);
  boundary.menu.forEach((row,index)=>{
    const page=String(Math.floor(index/pageSize));
    const id=row.candidate.id, previous=observed.get(id), score=decision.scores?.[id];
    (pages[page]??=[]).push({index:index+1,candidate_id:id,choices:choices(row.choices),
      anchor:row.anchor===true,native_forecast_tok_s:finite(row.native_forecast_tok_s),
      native_priority:finite(row.native_priority),native_selected:boundary.native_selected_ids.includes(id),
      selected:decision.selected_candidate_ids.includes(id),forecast_tok_s:finite(score?.forecast_tok_s),
      acquisition:finite(score?.acquisition),...(previous && {prior_measurement:measurement(previous)})});
  });
  boundary.snapshot.observations.forEach((row,index)=>{
    (history[String(Math.floor(index/pageSize))]??=[]).push(measurement(row));
  });
  const selectedRow=boundary.menu.find(row=>row.candidate.id===job.matrix.candidate_id);
  return {...scope,menu_status:'Verified frozen Factory boundary',boundary_number:boundary.boundary_number,
    ranking_diagnostics:rankingDiagnostics(decision.strategy),
    measurement_pack:measurementPack(job,selectedRow),
    policy:decision.strategy?.policy?.method??null,ranking_objective:decision.strategy?.ranking_objective??null,
    candidate_count:boundary.menu.length,challenger_count:boundary.menu.filter(row=>!row.anchor).length,
    history_count:boundary.snapshot.observations.length,menu_pages:pages,history_pages:history};
}

const label=(value,limit=120)=>typeof value==='string' && value.length<=limit?value:null;
const policyPin=pin=>pin && label(pin.method) && hash(pin.revision)?{method:pin.method,revision:pin.revision}:null;

function rankingDiagnostics(strategy) {
  if (strategy?.schema!=='factory.matrix-prediction-strategy/1') return null;
  const rule=strategy.rule??{};
  const ruleKeys=['name','error','max_folds','min_folds','min_training','min_mean_gain','must_win_majority'];
  const folds=(strategy.folds??[]).slice(0,16).filter(fold=>hash(fold.report_sha256) && Number.isSafeInteger(fold.training_count));
  const approved=(strategy.approved_policies??[]).slice(0,12).map(policyPin).filter(Boolean);
  const errorEntries=approved.flatMap(({method})=>{
    const row=strategy.policy_errors?.[method];
    if (!Number.isFinite(row?.mean_error) || !Array.isArray(row.fold_errors) ||
        row.fold_errors.length!==folds.length || !row.fold_errors.every(Number.isFinite)) return [];
    return [[method,{mean_error:row.mean_error,fold_errors:row.fold_errors}]];
  });
  const errors=Object.fromEntries(errorEntries);
  const incumbent=errors[strategy.incumbent];
  const comparisons=incumbent && Number.isFinite(rule.min_mean_gain) ? errorEntries.flatMap(([method,challenger])=>{
    if (method===strategy.incumbent || !incumbent.fold_errors.length) return [];
    const sum=values=>values.reduce((total,value)=>total+value,0);
    const mean_gain=(sum(incumbent.fold_errors)-sum(challenger.fold_errors))/incumbent.fold_errors.length;
    const wins=challenger.fold_errors.filter((error,index)=>error<incumbent.fold_errors[index]).length;
    return [{method,incumbent:strategy.incumbent,mean_gain,min_mean_gain:rule.min_mean_gain,
      winning_folds:wins,folds:incumbent.fold_errors.length,meets_minimum:mean_gain>=rule.min_mean_gain,
      wins_majority:wins>incumbent.fold_errors.length/2}];
  }):[];
  return {
    controller:policyPin(strategy.controller),policy:policyPin(strategy.policy),approved_policies:approved,
    requested_incumbent:label(strategy.requested_incumbent),incumbent:label(strategy.incumbent),
    reason:label(strategy.reason,512),ranking_objective:label(strategy.ranking_objective),
    rule:Object.fromEntries(ruleKeys.flatMap(key=>{
      const value=rule[key];
      return label(value) || Number.isFinite(value) || typeof value==='boolean'?[[key,value]]:[];
    })),
    passing_count:Number.isSafeInteger(strategy.passing_count)?strategy.passing_count:null,
    folds:folds.map(({report_sha256,training_count})=>({report_sha256,training_count})),
    policy_errors:errors,
    ...(comparisons.length && {calculation_from_recorded_folds:comparisons}),
    unavailable_methods:approved.filter(({method})=>Object.hasOwn(strategy.unavailable??{},method)).map(({method})=>method),
  };
}

function measurementPack(job,row) {
  const sha256=job.subject?.model_sha256;
  if (!hash(sha256)) return null;
  const option=row.sealed_options?.find(option=>option.dimension==='D' && option.identity?.pack_sha256===sha256);
  return {sha256,format:label(option?.identity.format),option:label(option?.option)};
}

export function factorySelectionBrief(evidence,{includeDecisionDetails=false}={}) {
  if (!evidence) return null;
  const {menu_pages,history_pages,ranking_diagnostics,measurement_pack,physical_wave,...brief}=evidence;
  if (includeDecisionDetails || (physical_wave!==undefined && physical_wave!==evidence.wave)) brief.physical_wave=physical_wave;
  if (includeDecisionDetails) {
    if (ranking_diagnostics) brief.ranking_diagnostics=ranking_diagnostics;
    if (measurement_pack) brief.measurement_pack=measurement_pack;
  }
  if (!menu_pages) return brief;
  return {...brief,page_size:pageSize,menu_page_count:Object.keys(menu_pages).length,
    history_page_count:Object.keys(history_pages).length,read_paths:['/menu_pages/0','/history_pages/0'],
    menu_columns:['index','candidate_id','choices','anchor','native_forecast_tok_s','native_priority','native_selected','selected','forecast_tok_s','acquisition'],
    menu_complete:evidence.candidate_count<=24,history_complete:evidence.history_count<=24,
    menu:(evidence.candidate_count<=24?Object.values(menu_pages).flat():menu_pages[0]??[]).map(row=>
      [row.index,row.candidate_id,row.choices,row.anchor,row.native_forecast_tok_s,row.native_priority,
        row.native_selected,row.selected,row.forecast_tok_s,row.acquisition]),
    history:evidence.history_count<=24?Object.values(history_pages).flat():Object.values(history_pages).at(-1)??[]};
}


export function factorySelectorEvidenceForPrompt(c,owner,selection) {
  if (!selection || owner?.schema!=='rsi.factory-selector-source/1' || owner.status!=='verified' ||
      owner.report_sha256!==selection.report_sha256 || owner.decision_sha256!==selection.decision_sha256 ||
      !same(owner.selection_ref,selection.selection_ref) || !owner.source_ref) return null;
  const record=c.buildContext('orchestrator',[owner.source_ref])[0], source=record.payload.content;
  if (record.factory_id!==c.factoryId || record.payload.artifact_type!=='rsi_factory_selector_source' ||
      source.case_id!==owner.case_id || source.report_sha256!==selection.report_sha256 ||
      source.decision_sha256!==selection.decision_sha256 || !same(source.selection_ref,selection.selection_ref))
    throw Error('Selector source proof differs from the verified selection');
  const wanted=new Set(['_rank_methods','_relative_error']);
  const predicate=(source.sources??[]).flatMap(file=>(file.excerpts??[]).flatMap(excerpt=>
    wanted.has(excerpt.symbol) && typeof excerpt.source==='string' && Buffer.byteLength(excerpt.source)<=4096 ?
      [{path:file.path,sha256:file.sha256,symbol:excerpt.symbol,line:excerpt.line,source:excerpt.source}]:[])).slice(0,2);
  return {...owner,predicate,full_source_pointer:'/payload/content/sources',training_pointer:'/payload/content/trace/prior_rows'};
}
