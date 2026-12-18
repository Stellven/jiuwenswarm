// Read back the exact UC6-verified predecessor delivery selected as a successor seed.
import {readFileSync,realpathSync} from 'node:fs';
import path from 'node:path';
import {digest} from '../rsi/records/index.js';

const same=(a,b)=>a!==undefined && b!==undefined && digest(a)===digest(b);
const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);

function verifyJunit(directory,proof) {
  if (!directory || !sha(proof?.junit_sha256) || !proof.junit || proof.result!=='passed' ||
      proof.test?.split('::').at(-1)!=='test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry')
    throw Error('Successor requires a verified native UC6 result');
  const root=realpathSync(path.join(directory,'managed-evidence'));
  const file=realpathSync(path.resolve(root,proof.junit));
  const relative=path.relative(root,file);
  if (!relative || path.isAbsolute(relative) || relative.split(path.sep)[0]==='..' ||
      digest(readFileSync(file))!==proof.junit_sha256)
    throw Error('Successor native UC6 evidence bytes differ from the verified receipt');
}

export function verifiedSuccessorSeed(c,route,pin,directory) {
  const budget=c.status().budget;
  const transfer=c.store.events({type:'qualification_study_scope_transferred'}).map(row=>row.payload).findLast(row=>
    row.factory_id===c.factoryId && row.budget_id===budget?.id && row.successor.enrollment_sha256===pin &&
    row.successor.case_id===route.case_id && row.successor.id===route.study_id);
  if (!transfer) return null;
  const previous=transfer.previous.enrollment_sha256;
  const scoped=row=>row.factory_id===c.factoryId && row.case_id===route.case_id;
  const started=c.store.events({type:'engine_qualification_started'}).find(row=>scoped(row.payload) &&
    row.payload.enrollment===previous && row.payload.study_id===route.study_id);
  const verified=c.store.events({type:'engine_qualification_released'}).find(row=>scoped(row.payload) &&
    row.payload.enrollment===previous && row.payload.request_id===route.seed.request_id &&
    row.payload.observation?.receipt_digest===route.seed.report_sha256);
  const release=verified?.payload;
  if (!started || !release || release.observation.status!=='measured')
    throw Error('Successor seed is not an exact UC6 release from the transferred predecessor');
  const reservation=c.store.events({type:'engine_qualification_reserved'}).find(row=>scoped(row.payload) &&
    row.payload.enrollment===previous && row.payload.study_id===route.study_id && row.payload.job.job_id===release.job_id);
  const delivery=c.store.events({type:'engine_qualification_delivery'}).find(row=>scoped(row.payload) &&
    row.payload.enrollment===previous && row.payload.job_id===release.job_id);
  const reserved=reservation?.payload, delivered=delivery?.payload, job=reserved?.job;
  const managed=delivered?.delivery;
  if (!reserved || !delivered || !(started.seq<reservation.seq && reservation.seq<delivery.seq && delivery.seq<verified.seq) ||
      managed?.job_id!==job.job_id || managed.factory_home!==route.factory_home || managed.request_id!==release.request_id ||
      managed.report_sha256!==release.observation.receipt_digest || managed.engine_id!==job.subject.executable_sha256 ||
      release.number!==reserved.number || job.matrix.wave!==(release.physical_wave??release.number) ||
      (reserved.physical_wave!==undefined && reserved.physical_wave!==job.matrix.wave) || !same(release.selection_ref,reserved.selection_ref) ||
      !same(release.observation.candidate,reserved.candidate) || release.observation.comparison_digest!==reserved.comparison_digest ||
      release.observation.speed!==delivered.speed || release.observation.parity!==delivered.parity)
    throw Error('Successor seed differs from the original reservation, Manager delivery or released observation');

  const selection=c.store.resolve(reserved.selection_ref), selectionData=selection.payload.content;
  const decision=selectionData.cdr_report?.prediction??selectionData.fixed_control??selectionData.confirmation??selectionData.native_counterfactual;
  const id=job.matrix.candidate_id;
  const response=c.store.resolve(delivered.response_ref), worker=response.payload.content;
  const report=JSON.parse(worker.report_json);
  if (selection.factory_id!==c.factoryId || selection.payload.artifact_type!=='rsi_matrix_selection' ||
      (decision?.decision_digest??decision?.decision_sha256)!==job.matrix.decision_sha256 ||
      !(decision.selected_candidate_ids?.includes(id) || decision.candidate_id===id) ||
      response.factory_id!==c.factoryId || response.payload.artifact_type!=='rsi_engine_experiment_receipt' ||
      !same(worker.request,job) || !same(worker.managed,managed) || digest(worker.report_json)!==worker.report_sha256 ||
      report.tok_s!==delivered.speed || (report.parity && report.stable)!==delivered.parity)
    throw Error('Successor seed differs from the frozen Factory choice or original worker report');

  const proposal=c.store.resolve(release.proposal_ref), seedRef=proposal.refs[0];
  const observer=c.store.events({type:'engine_improvement_requested'}).findLast(row=>row.seq<verified.seq &&
    scoped(row.payload) && same(row.payload.source_ref,seedRef) && row.payload.request_id===release.request_id &&
    row.payload.report_sha256===release.observation.receipt_digest);
  const seed=observer?.payload;
  if (!seed || proposal.factory_id!==c.factoryId || proposal.payload.artifact_type!=='rsi_diagnosis_advisory' ||
      proposal.payload.content.improvement?.report_sha256!==release.observation.receipt_digest)
    throw Error('Successor seed lacks the observer proposal for this exact delivered report');
  const source=c.store.resolve(seed.source_ref), original=source.payload.content;
  const qualification=original.qualification;
  if (source.factory_id!==c.factoryId || source.payload.artifact_type!=='rsi_engine_observation' ||
      original.report_sha256!==release.observation.receipt_digest || original.engine_id!==managed.engine_id ||
      qualification?.enrollment!==previous || qualification.wave!==release.number ||
      !same(qualification.selection,reserved.selection_ref) || !same(qualification.receipt,delivered.response_ref))
    throw Error('Observer evidence is not bound to the prior native delivery and selection');

  const proof=release.uc6, uc6=proof?.evidence;
  const proposalPin=uc6?.improvement_ref;
  const matchesProposal=typeof proposalPin==='string'
    ? proposalPin.match(/[a-f0-9]{64}/g)?.includes(release.proposal_ref.sha256)
    : proposalPin?.sha256===release.proposal_ref.sha256;
  if (!matchesProposal || uc6?.case_id!==route.case_id || uc6?.request_id!==release.request_id ||
      uc6.report_sha256!==release.observation.receipt_digest || uc6.engine_id!==managed.engine_id ||
      uc6.package_id!==managed.package_id || uc6.release_digest!==managed.release_digest)
    throw Error('Successor UC6 selectors differ from the prior case, Manager report or observer proposal');
  verifyJunit(directory,proof);
  return {seed,original,proof:{junit_sha256:proof.junit_sha256,proposal_ref:release.proposal_ref},
    successor_release:{previous_enrollment:previous,job_id:release.job_id,wave:release.number,...(release.physical_wave!==undefined && {physical_wave:release.physical_wave}),
      request_id:release.request_id,
      report_sha256:managed.report_sha256,selection:reserved.selection_ref,proposal:release.proposal_ref,receipt:delivered.response_ref,
      choices:job.matrix.choices,uc6_sha256:proof.junit_sha256,measured_tok_s:delivered.speed,parity:delivered.parity,
      policy:route.prediction_context.expected_policy,...(transfer.candidate_revision && {candidate_revision:transfer.candidate_revision})}};
}
