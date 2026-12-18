// Prepare the matched confirmation enrollment for a separate human review. No activation.
import {mkdirSync,readFileSync,writeFileSync} from 'node:fs';
import path from 'node:path';
import {pathToFileURL} from 'node:url';
import {Store} from '../rsi/store/index.js';
import {digest} from '../rsi/records/index.js';
import {bestPassingAmendedConfirmation,bestPassingConfirmation,confirmationArms,confirmationEnrollment,confirmationOrder} from './confirmation-study.mjs';
import {performanceStudyState,qualificationRoute} from './qualification-wave.mjs';

export function prepareStudyConfirmation(store,source,controlJob,candidateJob,factoryTaskHome,amendment) {
  const {route,pin}=source;
  const c={factoryId:route.factory_id,store};
  const state=store.events({type:'controller_state'}).findLast(({payload})=>payload.factoryId===route.factory_id)?.payload;
  const budget=state?.budget;
  const transfer=store.events({type:'qualification_study_scope_transferred'}).findLast(({payload})=>
    payload.factory_id===route.factory_id && payload.budget_id===budget?.id &&
    payload.phase==='search' && payload.successor.enrollment_sha256===pin)?.payload;
  if (!transfer || !route.performance_study || (route.performance_phase??'search')!=='search' ||
      budget.study_scope?.enrollment_sha256!==pin)
    throw Error('Confirmation preparation requires the active approved challenger enrollment');
  if (amendment===undefined && transfer.followthrough && (controlJob!==transfer.followthrough.control_job_id || candidateJob!=='best'))
    throw Error('Confirmation must use the preregistered control and deterministic best candidate');
  const policy={method:'rsi_generated',revision:transfer.candidate_revision};
  const plan={control_job_id:controlJob,candidate_job_id:candidateJob,repeats_per_arm:2,
    order:confirmationOrder(2),policy,...(amendment!==undefined && {search_enrollment_sha256:pin})};
  const matched={...route,performance_phase:'confirmation',performance_confirmation:plan,max_jobs:plan.order.length,
    factory_task_home:factoryTaskHome,...(amendment!==undefined && {confirmation_amendment:amendment}),
    allowed_actions:route.allowed_actions.filter(action=>['predict','profile','retrieve_evidence'].includes(action)),
    objective:'Confirm the exact released control and candidate on the matched native workload protocol in the sealed ABBA order.'};
  delete matched.fixed_control;
  delete matched.performance_native_counterfactual;
  if (amendment!==undefined) {
    const best=bestPassingAmendedConfirmation(c,matched,plan);
    if (controlJob!==best.control_job_id || (candidateJob!=='best' && candidateJob!==best.candidate_job_id))
      throw Error('Amended confirmation requires the best verified native default and generated jobs');
    plan.candidate_job_id=best.candidate_job_id;
  } else if (candidateJob==='best') {
    plan.candidate_job_id=bestPassingConfirmation(c,route,controlJob,policy);
  }
  confirmationEnrollment(matched);
  const arms=confirmationArms(c,matched,plan);
  const latest=store.events({type:'engine_qualification_released'}).findLast(({payload})=>
    payload.factory_id===route.factory_id && payload.case_id===route.case_id && payload.enrollment===pin)?.payload;
  const study=performanceStudyState(c,matched);
  if (!latest || study.stage!=='confirmation' || study.remaining<matched.max_jobs)
    throw Error('Confirmation slots or verified continuation evidence are unavailable');
  matched.seed={request_id:latest.request_id,report_sha256:latest.observation.receipt_digest};
  return {matched,arms,transfer,budget};
}

function main([operations,sourceFile,controlJob,candidateJob,dest,amendmentFile]) {
  if (!dest) throw Error('Usage: prepare-study-confirmation.mjs OPERATIONS ACTIVE_ENROLLMENT CONTROL_JOB_ID CANDIDATE_JOB_ID NEW_OUTPUT_DIRECTORY [AUTHORIZATION_JSON]');
  const directory=path.resolve(dest);
  const source=qualificationRoute(sourceFile);
  const amendment=amendmentFile===undefined?undefined:JSON.parse(readFileSync(amendmentFile,'utf8'));
  const store=new Store(path.join(operations,'controller'),{readOnly:true});
  let prepared;
  try {
    store.db.exec('BEGIN');
    store.verifyJournal();
    prepared=prepareStudyConfirmation(store,source,controlJob,candidateJob,path.join(directory,'factory'),amendment);
  } finally {store.close();}
  mkdirSync(directory,{mode:0o700});
  const write=(name,value)=>writeFileSync(path.join(directory,name),JSON.stringify(value,null,2)+'\n',{flag:'wx',mode:0o600});
  const {matched,arms,transfer,budget}=prepared;
  write('enrollment-for-review.json',matched);
  const evidence={status:'review_required',previous_enrollment_sha256:source.pin,
    successor_enrollment_sha256:digest(readFileSync(path.join(directory,'enrollment-for-review.json'))),
    budget_id:budget.id,expires_at:budget.expires_at,study_id:matched.study_id,case_id:matched.case_id,
    qualification_ref:transfer.qualification_ref,candidate_revision:transfer.candidate_revision,
    order:matched.performance_confirmation.order,
    ...(matched.confirmation_amendment && {confirmation_amendment:matched.confirmation_amendment}),
    arms:arms.map(arm=>({arm:arm.arm,choices:arm.choices,
      source_job_id:arm.source_job_id,source_report_sha256:arm.source_report_sha256,protocol:arm.config}))};
  write('review.json',evidence);
  console.log(JSON.stringify(evidence));
}

if (process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  try {main(process.argv.slice(2));}
  catch(error) {console.error(error.message);process.exitCode=1;}
}
