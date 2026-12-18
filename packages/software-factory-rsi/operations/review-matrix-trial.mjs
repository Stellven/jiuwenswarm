// Export an exact screened candidate and released history for human review only.
import {execFileSync} from 'node:child_process';
import {existsSync,mkdirSync,readFileSync,realpathSync,unlinkSync,writeFileSync} from 'node:fs';
import path from 'node:path';
import {DatabaseSync} from 'node:sqlite';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {digest} from '../rsi/records/index.js';
import {Store} from '../rsi/store/index.js';
import {performanceStudyState,qualificationRoute} from './qualification-wave.mjs';
import {qualificationTrial} from './qualify-engine.mjs';
import {confirmationOrder} from './confirmation-study.mjs';

const same=(a,b)=>digest(a)===digest(b);
const json=file=>JSON.parse(readFileSync(file));
const RESPONSE='engine-experiment-response.json';

function within(root,leaf) {
  const base=realpathSync(root),file=realpathSync(path.resolve(base,leaf));
  const relative=path.relative(base,file);
  if (!relative || path.isAbsolute(relative) || relative.split(path.sep)[0]==='..')
    throw Error('Evidence path is outside its retained artifact store');
  return file;
}

function releasedSubject(store,factory,operations,route,release,reserved,delivery,catalog) {
  const observation=release.observation, managed=delivery.delivery, job=reserved.job;
  const evidence=release.uc6, proof=evidence?.evidence;
  if (reserved.fixed_control || release.fixed_control || !same(release.selection_ref,reserved.selection_ref) ||
      job.job_id!==release.job_id || managed.job_id!==job.job_id || managed.factory_home!==route.factory_home ||
      managed.request_id!==release.request_id || managed.report_sha256!==observation.receipt_digest ||
      managed.engine_id!==job.subject.executable_sha256 || !same(reserved.candidate,observation.candidate) ||
      reserved.comparison_digest!==observation.comparison_digest || evidence?.result!=='passed' ||
      evidence.test?.split('::').at(-1)!=='test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry' ||
      proof?.request_id!==release.request_id || proof.report_sha256!==observation.receipt_digest ||
      proof.case_id!==route.case_id || proof.engine_id!==managed.engine_id ||
      typeof proof.improvement_ref!=='string' || !release.proposal_ref?.sha256 ||
      !proof.improvement_ref.match(/[a-f0-9]{64}/g)?.includes(release.proposal_ref.sha256))
    throw Error('A released matrix observation differs from its reservation, Manager delivery or UC6 proof');
  const junit=within(path.join(operations,'managed-evidence'),evidence.junit);
  if (digest(readFileSync(junit))!==evidence.junit_sha256) throw Error('Changed UC6 JUnit evidence');
  const {artifact_type,content:{managed:retained,...worker}}=store.resolve(delivery.response_ref).payload;
  if (artifact_type!=='rsi_engine_experiment_receipt' || !same(retained,managed) || !same(worker.request,job))
    throw Error('Controller receipt differs from the native worker request');

  const retainedReport=factory.prepare('SELECT [values] FROM observations WHERE task_id=? AND obs_id=?')
    .get(managed.task_id,managed.request_id+':report');
  const files=retainedReport && JSON.parse(retainedReport.values);
  const attachment=files?.files?.find(file=>file.name===RESPONSE);
  const row=attachment && factory.prepare('SELECT location,sha256 FROM artifacts WHERE task_id=? AND artifact_id=? AND complete=1')
    .get(managed.task_id,attachment.artifact_id);
  if (files?.valid!==true || !row || row.sha256!==attachment.sha256)
    throw Error('Native Factory report or original worker attachment is unavailable');
  const response_path=within(route.factory_home,row.location);
  const bytes=readFileSync(response_path);
  if (digest(bytes)!==row.sha256 || !same(JSON.parse(bytes),worker))
    throw Error('Original worker attachment differs from the verified Controller receipt');
  const measured=JSON.parse(worker.report_json);
  if (observation.status!=='measured' || observation.speed!==delivery.speed ||
      observation.speed!==measured.tok_s || observation.parity!==delivery.parity ||
      observation.parity!==(measured.parity && measured.stable))
    throw Error('Released measure and parity differ from the original worker attachment');
  const axes={C:'compute',D:'data',R:route.runtime_slot};
  const choices=Object.fromEntries(Object.entries(axes).map(([axis,slot])=>[
    axis,job.matrix.choices[slot]==='stock' ? catalog.stock[axis] : job.matrix.choices[slot],
  ]));
  return {factory_home:managed.factory_home,task_id:managed.task_id,request_id:managed.request_id,
    package_id:managed.package_id,report_sha256:managed.report_sha256,job_id:job.job_id,response_path,choices};
}

function readTrial(operations,source,review) {
  const {route,pin}=source;
  if (review?.status!=='trial_review' || review.action!=='prediction_cc' || review.enrollment!==pin ||
      !route.performance_study || !route.fixed_control || !review.result_ref)
    throw Error('Expected the reviewed prediction trial from the original bounded Stock study');
  const catalogBytes=readFileSync(route.fixed_control.source_catalog);
  if (digest(catalogBytes)!==route.fixed_control.source_catalog_sha256) throw Error('Changed source catalog');
  const catalog=JSON.parse(catalogBytes);
  const store=new Store(path.join(operations,'controller'),{readOnly:true});
  const factory=new DatabaseSync(path.join(route.factory_home,'factory.sqlite'),{readOnly:true});
  try {
    store.db.exec('BEGIN');
    store.verifyJournal();
    const controller={factoryId:route.factory_id,store};
    const trial=qualificationTrial(controller,source,{trial_enrollment:pin,action:review.action,
      request_ref:review.request_ref,result_ref:review.result_ref,status:review.trial?.status});
    if (!trial || !same(trial.trial,review.trial)) throw Error('Trial review does not match the immutable Controller result');
    const candidate=trial.trial.candidate;
    const scoped=row=>row.factory_id===route.factory_id && row.case_id===route.case_id;
    const result=store.events({type:'rsi_capability_result'}).find(({payload})=>
      scoped(payload) && payload.ref?.id===trial.result_ref.id && payload.ref.sha256===trial.result_ref.sha256);
    const events=type=>store.events({type}).filter(row=>row.seq<result?.seq &&
      scoped(row.payload) && row.payload.enrollment===pin);
    const verified=events('engine_qualification_released');
    const released=verified.filter(({payload})=>!payload.fixed_control);
    const control=verified.find(({payload})=>payload.fixed_control?.source_job_id===route.fixed_control.source_job_id &&
      payload.fixed_control.source_report_sha256===route.fixed_control.source_report_sha256 &&
      payload.observation?.parity===true && payload.uc6?.result==='passed')?.payload;
    const reserved=events('engine_qualification_reserved');
    const delivered=events('engine_qualification_delivery');
    const study=performanceStudyState(controller,route);
    const state=store.events({type:'controller_state'}).findLast(({payload})=>payload.factoryId===route.factory_id)?.payload;
    const budget=state?.budget;
    const start=route.prediction_context.history;
    if (!result || !candidate || !control || route.performance_study.confirmation_jobs<4 ||
        candidate.origin_campaign_id!==route.prediction_context.campaign_id ||
        candidate.history_count!==start.length+released.length || !released.length ||
        catalog.history.length!==start.length || !study?.remaining || !budget?.id ||
        budget.study_scope?.id!==route.study_id || budget.study_scope.enrollment_sha256!==pin ||
        !Number.isSafeInteger(budget.tokens) || !Number.isSafeInteger(budget.spent?.tokens))
      throw Error('Trial history or remaining allowance differs from the original study');
    const request=store.resolve(trial.request_ref).payload.content;
    const last=released.at(-1).payload;
    if (request.report_sha256!==last.observation.receipt_digest)
      throw Error('Reviewed proposal is not grounded in the last released measurement');
    catalog.history.push(...released.map(({payload,seq})=>{
      const reservation=reserved.find(row=>row.payload.job.job_id===payload.job_id);
      const measurement=delivered.find(row=>row.payload.job_id===payload.job_id);
      if (!reservation || !measurement || !(reservation.seq<measurement.seq && measurement.seq<seq))
        throw Error('Released history lacks ordered reservation and Manager receipt evidence');
      return releasedSubject(store,factory,operations,route,payload,reservation.payload,measurement.payload,catalog);
    }));
    return {candidate,catalog,study,budget,last,trial,control,history:[...start,...released.map(row=>row.payload.observation)]};
  } finally {
    factory.close();
    store.close();
  }
}

function write(file,value) {
  writeFileSync(file,JSON.stringify(value,null,2)+'\n',{flag:'wx',mode:0o600});
}

function main([directory,sourceFile,reviewFile,campaign,destination]) {
  if (!destination || !/^[a-z0-9][a-z0-9-]{0,79}$/.test(campaign??''))
    throw Error('Usage: review-matrix-trial.mjs OPERATIONS ENROLLMENT TRIAL_REVIEW NEW_CAMPAIGN NEW_OUTPUT_DIR');
  const operations=realpathSync(directory), source=qualificationRoute(sourceFile);
  const {route}=source;
  if (campaign===route.prediction_context.campaign_id) throw Error('Use a future isolated prediction campaign ID');
  const {candidate,catalog,study,budget,last,history,trial,control}=readTrial(operations,source,json(reviewFile));
  const output=path.resolve(destination);
  mkdirSync(output,{mode:0o700});
  const subjects=path.join(output,'subjects.json'), definition=path.join(output,'candidate.json');
  const preflight=path.join(output,'prepared-policy.json');
  write(subjects,catalog);
  write(definition,candidate);
  const repo=fileURLToPath(new URL('../../../',import.meta.url));
  let prepared;
  try {
    execFileSync(process.env.RSI_MANAGED_PYTHON??'python3',['-B',fileURLToPath(new URL('qualify_matrix.py',import.meta.url)),
      '--subjects',subjects,'--generated-candidate',definition,'--compare-generated','--campaign',campaign,
      '--model-id',route.selection.model_id,'--target',route.selection.target_profile,'--seed',String(route.prediction_context.seed),
      '--waves',String(study.remaining),'--seed-request',last.request_id,'--seed-report',last.observation.receipt_digest,
      '--manager-url',route.manager_url,'--manager-config',route.manager_config,'--output',preflight,
      '--actions',...route.allowed_actions],{cwd:repo,env:{...process.env,PYTHONPATH:repo},stdio:['ignore','pipe','inherit']});
    prepared=json(preflight);
  } finally {
    if (existsSync(preflight)) unlinkSync(preflight);
  }
  if (!same(prepared.prediction_context.history,history) || !same(prepared.selection,route.selection) ||
      existsSync(prepared.prediction_context.database))
    throw Error('Native preparation did not reproduce the exact released chronology and physical menu');
  const enrollment=path.join(output,'enrollment-for-review.json');
  const confirmation_followthrough={control_job_id:control.job_id,order:confirmationOrder(2),
    selection_rule:'best_passing_same_pack_q4_under_approved_policy'};
  write(enrollment,{...prepared,study_id:route.study_id,performance_study:route.performance_study,confirmation_followthrough,
    performance_phase:'search',performance_native_counterfactual:true,objective:route.objective,capabilities:route.capabilities??{}});
  const packet={status:'review_required',case_id:route.case_id,study_id:route.study_id,
    previous_enrollment_sha256:source.pin,successor_enrollment_sha256:digest(readFileSync(enrollment)),
    approval_subject:prepared.approval_subject,policy:prepared.prediction_context.expected_policy,
    candidate_revision:candidate.revision,definition:candidate.definition,comparison:trial.trial.comparison,
    trial_result_ref:trial.result_ref,history_sha256:digest(history),history_count:history.length,
    remaining_search_jobs:study.remaining,retained_budget_id:budget.id,confirmation_followthrough,
    token_allowance:budget.tokens,tokens_spent_at_export:budget.spent.tokens,
    required_authority:'Exact human approval and successor study-scope handoff on the existing allowance. No admission was recorded.'};
  write(path.join(output,'review.json'),packet);
  console.log(JSON.stringify(packet));
}

if (process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  try {main(process.argv.slice(2));}
  catch(error) {console.error(error.message);process.exitCode=1;}
}
