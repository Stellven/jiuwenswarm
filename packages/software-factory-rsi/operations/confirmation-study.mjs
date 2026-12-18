// Bind matched repeats to two already released physical jobs in the same study.
import {readFileSync} from 'node:fs';
import {digest} from '../rsi/records/index.js';

const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const same=(a,b)=>digest(a)===digest(b);

export function confirmationOrder(repeats) {
  return Array.from({length:repeats},(_,pair)=>pair%2 ? ['candidate','control'] : ['control','candidate']).flat();
}

export function confirmationEnrollment(route) {
  const amendment=confirmationAmendment(route);
  const plan=route.performance_confirmation;
  if (route.performance_phase!=='confirmation' && plan===undefined) return null;
  if (route.performance_phase!=='confirmation' || !route.performance_study || !plan || route.fixed_control ||
      !Number.isSafeInteger(plan.repeats_per_arm) || plan.repeats_per_arm<1 ||
      route.max_jobs!==2*plan.repeats_per_arm || route.max_jobs>route.performance_study.confirmation_jobs ||
      !Array.isArray(plan.order) || !same(plan.order,confirmationOrder(plan.repeats_per_arm)) ||
      !sha(plan.control_job_id) || !sha(plan.candidate_job_id) || plan.control_job_id===plan.candidate_job_id ||
      (amendment && (plan.repeats_per_arm!==2 || !sha(plan.search_enrollment_sha256))) ||
      plan.policy?.method!=='rsi_generated' || !sha(plan.policy.revision) ||
      !Array.isArray(route.allowed_actions) || route.allowed_actions.some(a=>!['predict','profile','retrieve_evidence'].includes(a)))
    throw Error('Confirmation requires equal matched repeats of exact released control and generated-policy jobs');
  return plan;
}

export function confirmationAmendment(route) {
  const amendment=route.confirmation_amendment;
  if (amendment===undefined) return null;
  const text=value=>typeof value==='string' && value.trim() && value.length<=2000;
  if (route.performance_phase!=='confirmation' || !amendment || Object.keys(amendment).length!==6 ||
      amendment.selection_rule!=='best_default_vs_generated_same_pack' || !sha(amendment.model_sha256) ||
      !same(amendment.order,confirmationOrder(2)) || !text(amendment.approval_id) ||
      !text(amendment.operator_id) || !text(amendment.decision_ref) ||
      !route.selection.slots.some(slot=>slot.dimension==='D' && slot.options.some(option=>
        option.matrix_identity?.pack_sha256===amendment.model_sha256)))
    throw Error('Confirmation amendment must bind the exact enrolled pack, four-job order and human decision');
  return amendment;
}

export function bestPassingAmendedConfirmation(c,route,plan) {
  const amendment=confirmationAmendment(route);
  const {model_sha256}=amendment;
  const scoped=type=>c.store.events({type}).filter(({payload})=>
    payload.factory_id===c.factoryId && payload.case_id===route.case_id);
  const delivery=new Map(scoped('engine_qualification_delivery').map(row=>[row.payload.job_id,row]));
  const released=new Map(scoped('engine_qualification_released').map(row=>[row.payload.job_id,row]));
  const scored=[];
  for (const {seq,payload:row} of scoped('engine_qualification_reserved')) {
    const {job}=row;
    if (row.study_id!==route.study_id || row.performance_phase!=='search' ||
        !['stock','search'].includes(row.performance_stage) || row.dispatch_authority ||
        row.fixed_control || row.confirmation || row.native_counterfactual || job.subject.model_sha256!==model_sha256)
      continue;
    const d=delivery.get(job.job_id), r=released.get(job.job_id), obs=r?.payload.observation;
    const receipt=d?.payload, release=r?.payload;
    if (!d || !r || !(seq<d.seq && d.seq<r.seq) || receipt.enrollment!==row.enrollment ||
        release.enrollment!==row.enrollment || obs?.status!=='measured' || obs.parity!==true ||
        !Number.isFinite(obs.speed) || obs.speed<=0 || receipt.parity!==true || obs.speed!==receipt.speed ||
        release.uc6?.result!=='passed' || !sha(release.uc6.junit_sha256) ||
        receipt.delivery?.job_id!==job.job_id || release.request_id!==receipt.delivery.request_id ||
        obs.receipt_digest!==receipt.delivery.report_sha256 || !same(obs.candidate,row.candidate) ||
        !same(release.selection_ref,row.selection_ref))
      continue;
    const selection=c.store.resolve(row.selection_ref);
    const decision=selection.payload.content.cdr_report?.prediction, policy=decision?.strategy?.policy;
    const candidate=job.matrix.candidate_id;
    if (selection.factory_id!==c.factoryId || selection.payload.artifact_type!=='rsi_matrix_selection' ||
        decision?.decision_digest!==job.matrix.decision_sha256 || !decision?.selected_candidate_ids?.includes(candidate))
      continue;
    const control=policy?.method==='stock' && decision.boundary?.native_selected_ids?.includes(candidate);
    const generated=row.performance_stage==='search' && row.enrollment===plan.search_enrollment_sha256 &&
      same(policy??null,plan.policy);
    if (!control && !generated) continue;
    const response=c.store.resolve(receipt.response_ref);
    const measurement=response.payload.content;
    if (response.factory_id!==c.factoryId || response.payload.artifact_type!=='rsi_engine_experiment_receipt' ||
        !response.refs.some(ref=>same(ref,row.selection_ref)) || !same(measurement.request,job) ||
        !same(measurement.managed,receipt.delivery) || digest(measurement.report_json)!==measurement.report_sha256)
      throw Error('Confirmation source differs from its sealed Factory or Lab delivery');
    const report=JSON.parse(measurement.report_json);
    if (report.parity!==true || report.stable!==true || report.tok_s!==obs.speed ||
        report.model_sha256!==model_sha256 || report.workloads_sha256!==route.workloads_sha256)
      continue;
    const {config}=confirmationBinding(route,job);
    if (report.gpu_uuid!==config.gpu_uuid || report.timing!==config.timing) continue;
    scored.push({job,control,generated,protocol:{config,comparison_digest:row.comparison_digest},speed:obs.speed});
  }
  scored.sort((a,b)=>b.speed-a.speed);
  const control=scored.find(row=>row.control);
  if (!control) throw Error('No verified passing native default release for the amended confirmation pack');
  const candidate=scored.find(row=>row.generated && same(row.protocol,control.protocol));
  if (!candidate || candidate.job.matrix.candidate_id===control.job.matrix.candidate_id)
    throw Error('No distinct best passing generated selection matches the native default control protocol');
  return {control_job_id:control.job.job_id,candidate_job_id:candidate.job.job_id};
}

export function bestPassingConfirmation(c,route,controlJob,policy) {
  const scoped=row=>row.factory_id===c.factoryId && row.case_id===route.case_id;
  const reservations=c.store.events({type:'engine_qualification_reserved'}).map(row=>row.payload)
    .filter(row=>scoped(row) && row.study_id===route.study_id);
  const control=reservations.find(row=>row.job.job_id===controlJob);
  const stockPack=route.selection.slots.find(slot=>slot.dimension==='D')?.options
    .find(option=>option.name==='stock')?.matrix_identity;
  if (!control || control.performance_stage!=='reference' || !control.fixed_control ||
      !/^q4(?:[_-]|$)/i.test(stockPack?.format??'') || stockPack.pack_sha256!==control.job.subject.model_sha256)
    throw Error('Matched confirmation requires the preregistered Q4 fixed reference');
  const eligible=new Map(reservations.filter(row=>row.performance_stage==='search' &&
    row.job.subject.model_sha256===stockPack.pack_sha256 && row.job.matrix.candidate_id!==control.job.matrix.candidate_id)
    .map(row=>[row.job.job_id,row]));
  const releases=c.store.events({type:'engine_qualification_released'}).map(row=>row.payload)
    .filter(row=>scoped(row) && eligible.has(row.job_id) && eligible.get(row.job_id).enrollment===row.enrollment &&
      row.observation?.parity===true && row.observation.status==='measured' && Number.isFinite(row.observation.speed) &&
      row.uc6?.result==='passed' && sha(row.uc6.junit_sha256));
  // Stable journal order decides an exact measured tie. Verify each recorded winning policy.
  return releases.sort((a,b)=>b.observation.speed-a.observation.speed).find(row=>{
    const reserved=eligible.get(row.job_id);
    const decision=c.store.resolve(reserved.selection_ref).payload.content.cdr_report?.prediction;
    return same(decision?.strategy?.policy??null,policy) && decision.decision_digest===reserved.job.matrix.decision_sha256 &&
      decision.selected_candidate_ids.includes(reserved.job.matrix.candidate_id);
  })?.job_id??null;
}

function confirmationBinding(route,job) {
  const {choices}=job.matrix;
  const bindings=route.bindings.filter(row=>Object.entries(row.choices).every(([slot,value])=>choices[slot]===value));
  const runtime=route.runtime_options.filter(row=>row.name===choices[route.runtime_slot]);
  if (bindings.length!==1 || runtime.length!==1 || bindings[0].config_sha256!==job.config_sha256 ||
      !same(bindings[0].subject,job.subject) || !same(runtime[0].recipe,job.recipe))
    throw Error('Confirmation physical recipe differs from its released job');
  const [binding]=bindings, bytes=readFileSync(binding.config);
  if (digest(bytes)!==binding.config_sha256) throw Error('Confirmation worker configuration changed');
  const config=JSON.parse(bytes);
  if (config.timing!=='client_stream' || typeof config.gpu_uuid!=='string' ||
      config.workloads_sha256!==route.workloads_sha256 || !Number.isSafeInteger(config.repeats) || config.repeats<1)
    throw Error('Confirmation requires pinned client stream timing, GPU and workload');
  return {binding,config:{gpu_uuid:config.gpu_uuid,timing:config.timing,workloads_sha256:config.workloads_sha256,
    repeats:config.repeats,first_seen:config.first_seen===true}};
}

export function confirmationArms(c,route,plan) {
  const read=type=>c.store.events({type}).filter(({payload})=>payload.factory_id===c.factoryId && payload.case_id===route.case_id);
  const amendment=confirmationAmendment(route);
  if (amendment) {
    const best=bestPassingAmendedConfirmation(c,route,plan);
    if (best.control_job_id!==plan.control_job_id || best.candidate_job_id!==plan.candidate_job_id)
      throw Error('Confirmation arms must be the best verified native default and generated releases on the approved pack');
  } else if (bestPassingConfirmation(c,route,plan.control_job_id,plan.policy)!==plan.candidate_job_id) {
    throw Error('Confirmation challenger must be the best eligible passing Q4 selection under the approved policy');
  }
  const reservations=read('engine_qualification_reserved'),deliveries=read('engine_qualification_delivery');
  const releases=read('engine_qualification_released');
  const bind=(jobId,arm)=>{
    const reserved=reservations.find(({payload})=>payload.study_id===route.study_id && payload.job.job_id===jobId);
    const delivery=deliveries.find(({payload})=>payload.job_id===jobId && payload.enrollment===reserved?.payload.enrollment);
    const released=releases.find(({payload})=>payload.job_id===jobId && payload.enrollment===reserved?.payload.enrollment);
    if (!reserved || !delivery || !released || !(reserved.seq<delivery.seq && delivery.seq<released.seq))
      throw Error('Confirmation source must be released from this study before registration');
    const original=reserved.payload, terminal=delivery.payload, release=released.payload, job=original.job;
    const selection=c.store.resolve(original.selection_ref).payload.content;
    const decision=selection.cdr_report?.prediction;
    if (release.observation?.status!=='measured' || release.observation.parity!==true || terminal.parity!==true ||
        release.uc6?.result!=='passed' || !sha(release.uc6.junit_sha256) ||
        release.request_id!==terminal.delivery?.request_id ||
        release.observation.receipt_digest!==terminal.delivery.report_sha256 ||
        !same(release.selection_ref,original.selection_ref) || !same(release.observation.candidate,original.candidate) ||
        (arm==='control' && !amendment && !['reference','stock'].includes(original.performance_stage)) ||
        (arm==='candidate' && (original.performance_stage!=='search' ||
          !same(decision?.strategy?.policy??null,plan.policy) || decision.decision_digest!==job.matrix.decision_sha256 ||
          !decision.selected_candidate_ids.includes(job.matrix.candidate_id))))
      throw Error('Confirmation source lacks its verified passing native release and policy evidence');
    const {binding,config}=confirmationBinding(route,job);
    return {arm,binding,choices:job.matrix.choices,recipe:job.recipe,candidate:original.candidate,
      comparison_digest:original.comparison_digest,source_job_id:jobId,source_report_sha256:release.observation.receipt_digest,config};
  };
  const control=bind(plan.control_job_id,'control'),candidate=bind(plan.candidate_job_id,'candidate');
  if (control.candidate.id===candidate.candidate.id || control.comparison_digest!==candidate.comparison_digest ||
      !same(control.config,candidate.config)) throw Error('Confirmation requires distinct candidates under the same measurement protocol');
  return [control,candidate];
}

// Freeze a single eligible native alternative from the very same learned menu.
export function nativeSearchCounterfactual(route,decision,learnedId) {
  if (!route.performance_native_counterfactual || decision.strategy?.policy?.method!=='rsi_generated' ||
      !sha(decision.decision_digest) || !sha(decision.subject_sha256)) return null;
  const rows=decision.boundary.menu.filter(row=>!row.anchor);
  const learned=rows.find(row=>row.candidate.id===learnedId);
  const nativeId=decision.boundary.native_selected_ids.find(id=>rows.some(row=>row.candidate.id===id));
  const native=rows.find(row=>row.candidate.id===nativeId);
  const stock=route.selection.slots.find(slot=>slot.dimension==='D')?.options
    .find(option=>option.name==='stock')?.matrix_identity;
  if (!learned || !native || learnedId===nativeId || learned.choices.data!=='stock' || native.choices.data!=='stock' ||
      !/^q4(?:[_-]|$)/i.test(stock?.format??'') || !sha(stock.pack_sha256)) return null;
  return {source_decision_sha256:decision.decision_digest,source_snapshot_sha256:decision.subject_sha256,
    learned_candidate_id:learnedId,candidate:native.candidate,choices:native.choices};
}

export function nativeCounterfactualArm(c,route,reservation,release) {
  const pinned=reservation.pending_native_counterfactual;
  const decision=c.store.resolve(reservation.selection_ref).payload.content.cdr_report.prediction;
  const reconstructed=nativeSearchCounterfactual(route,decision,reservation.candidate.id);
  if (!pinned || !reconstructed || !same(pinned,reconstructed) ||
      reservation.job.matrix.decision_sha256!==pinned.source_decision_sha256 ||
      release.job_id!==reservation.job.job_id || release.uc6?.result!=='passed')
    throw Error('Native counterfactual does not match the frozen learned menu and verified source delivery');
  const {choices}=pinned;
  const bindings=route.bindings.filter(row=>Object.entries(row.choices).every(([slot,value])=>choices[slot]===value));
  const runtime=route.runtime_options.filter(row=>row.name===choices[route.runtime_slot]);
  if (bindings.length!==1 || runtime.length!==1 || bindings[0].subject.model_sha256!==reservation.job.subject.model_sha256)
    throw Error('Native counterfactual has no same-pack physical worker');
  const [binding]=bindings;
  const bytes=readFileSync(binding.config);
  if (digest(bytes)!==binding.config_sha256) throw Error('Changed native counterfactual worker configuration');
  const config=JSON.parse(bytes);
  return {...pinned,arm:'native-counterfactual',binding,recipe:runtime[0].recipe,
    comparison_digest:reservation.comparison_digest,source_job_id:reservation.job.job_id,
    source_report_sha256:release.observation.receipt_digest,config};
}

export function confirmationSelection(route,arm,waveId) {
  return {...route.selection,wave_id:waveId,max_combos:1,dimension_shape:{C:1,D:1,R:1},
    parent_winner:arm.choices,expected_anchor:arm.choices};
}

export function confirmationDecision(arm,native,{enrollment,number,waveId,taskId}) {
  const report=native.cdr_report, ref=native.direct?.artifacts?.report;
  if (!native.verification?.done || native.direct?.mode!=='direct_combine_cdr' || native.direct.wave_id!==waveId ||
      report?.wave_id!==waveId || report.deliveries_budget!==1 || report.matrix?.length!==1 ||
      !same(report.matrix[0].choices,arm.choices) || !ref || digest(readFileSync(native.direct.report_path))!==ref.sha256)
    throw Error('Factory did not materialize the enrolled confirmation arm');
  const nativeComparison=arm.arm==='native-counterfactual';
  const proof={schema:nativeComparison?'rsi.matrix-native-counterfactual/1':'rsi.matrix-confirmation/1',
    arm:arm.arm,enrollment,ordinal:number,task_id:taskId,
    choices:arm.choices,source_job_id:arm.source_job_id,source_report_sha256:arm.source_report_sha256,
    candidate_id:arm.candidate.id,candidate_sha256:arm.candidate.digest,factory_report_sha256:ref.sha256,
    gpu_uuid:arm.config.gpu_uuid,timing:arm.config.timing,first_seen:arm.config.first_seen===true,
    ...(nativeComparison && {source_decision_sha256:arm.source_decision_sha256,
      source_snapshot_sha256:arm.source_snapshot_sha256,learned_candidate_id:arm.learned_candidate_id})};
  return {...proof,decision_sha256:digest(proof)};
}
