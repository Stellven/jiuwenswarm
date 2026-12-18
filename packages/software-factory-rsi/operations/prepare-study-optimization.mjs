// Read-only custody and native Factory preflight for one same-policy Q2 follow-on.
import {execFileSync} from 'node:child_process';
import {mkdirSync,readFileSync,realpathSync,writeFileSync} from 'node:fs';
import path from 'node:path';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {Store} from '../rsi/store/index.js';
import {digest} from '../rsi/records/index.js';
import {qualificationRoute} from './qualification-wave.mjs';

const sha=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const same=(a,b)=>a!==undefined && b!==undefined && digest(a)===digest(b);
const text=value=>typeof value==='string' && value.trim() && value.length<=2000;
const repo=fileURLToPath(new URL('../../../',import.meta.url));

function nativeCall(module,request) {
  return JSON.parse(execFileSync(process.env.RSI_MANAGED_PYTHON??'python3',
    ['-B','-m',module],{cwd:repo,input:JSON.stringify(request),
      env:{...process.env,PYTHONPATH:repo},timeout:120000,maxBuffer:8*1024*1024}));
}

const nativePrepare=request=>nativeCall('jiuwenswarm.factory.matrix_prediction',request);
const nativeGenerate=request=>nativeCall('jiuwenswarm.factory.optimization_menu',request);

function expandRuntime(route,parent,axes,generateMenu) {
  const original=route.runtime_options;
  const pins=new Set();
  for (const binding of route.bindings) {
    const bytes=readFileSync(binding.config);
    if (digest(bytes)!==binding.config_sha256) throw Error('Changed optimization worker launch pin');
    for (const key of Object.keys(JSON.parse(bytes).switches)) pins.add(key);
  }
  const {runtime_options}=generateMenu({parent,axes,runtime_options:original,pinned_switches:[...pins].sort()});
  const slot=route.selection.slots.find(row=>row.dimension==='R' && row.name===route.runtime_slot);
  if (!Array.isArray(runtime_options) || runtime_options.length<=original.length || runtime_options.length>original.length+8 ||
      !same(runtime_options.slice(0,original.length),original) || !slot ||
      !original.every(row=>slot.options.some(option=>option.name===row.name && same(option.matrix_identity?.recipe,row.recipe))))
    throw Error('Native runtime generation changed the sealed options or produced no additions');
  const names=new Set(original.map(row=>row.name)), recipes=new Set(original.map(row=>digest(row.recipe)));
  const options=[...slot.options];
  const added=new Set();
  for (const {name,recipe} of runtime_options.slice(original.length)) {
    if (typeof name!=='string' || !/^[a-z][a-z0-9_-]{0,127}$/.test(name) || names.has(name) ||
        !recipe || typeof recipe.flash_attention!=='boolean' || recipes.has(digest(recipe)))
      throw Error('Native runtime generation did not produce distinct valid recipe identities');
    names.add(name);
    recipes.add(digest(recipe));
    added.add(name);
    options.push({name,matrix_identity:{recipe},launch_flags:{'-fa':recipe.flash_attention?'on':'off'}});
  }
  const slots=route.selection.slots.map(row=>row===slot?{...slot,options}:row);
  return {runtime_options,slots,added,width:options.length};
}

function nativeRelease(store,root,route,reserved,event,delivery) {
  const {payload:row}=reserved, {payload:release}=event, {payload:returning}=delivery, job=row.job;
  const obs=release.observation, proof=release.uc6, witness=proof?.evidence, managed=returning.delivery;
  if (!(reserved.seq<delivery.seq && delivery.seq<event.seq) || release.enrollment!==row.enrollment ||
      returning.enrollment!==row.enrollment || obs?.status!=='measured' || obs.speed!==returning.speed ||
      obs.parity!==returning.parity || !same(obs.candidate,row.candidate) || !same(release.selection_ref,row.selection_ref) ||
      release.request_id!==managed?.request_id || obs.receipt_digest!==managed.report_sha256 ||
      managed.job_id!==job.job_id || managed.factory_home!==route.factory_home ||
      managed.engine_id!==job.subject.executable_sha256 || proof?.result!=='passed' || !sha(proof.junit_sha256) ||
      proof.test?.split('::').at(-1)!=='test_uc6_rsi_ingests_lab_receipt_and_surfaces_fresh_telemetry' ||
      witness?.case_id!==route.case_id || witness.request_id!==release.request_id ||
      witness.report_sha256!==obs.receipt_digest || witness.engine_id!==managed.engine_id ||
      witness.package_id!==managed.package_id || witness.release_digest!==managed.release_digest)
    throw Error('Optimization evidence differs from the reserved Factory job, Manager delivery or verified UC6 release');
  const junit=realpathSync(path.resolve(root,proof.junit)), relative=path.relative(root,junit);
  if (!relative || path.isAbsolute(relative) || relative.split(path.sep)[0]==='..' ||
      digest(readFileSync(junit))!==proof.junit_sha256)
    throw Error('Optimization UC6 evidence bytes changed');
  const proposal=typeof witness.improvement_ref==='string'
    ? witness.improvement_ref.match(/[a-f0-9]{64}/g)?.includes(release.proposal_ref?.sha256)
    : same(witness.improvement_ref,release.proposal_ref);
  const response=store.resolve(returning.response_ref), worker=response.payload.content;
  const selection=store.resolve(row.selection_ref);
  const decision=selection.payload.content.cdr_report?.prediction??selection.payload.content.confirmation??
    selection.payload.content.native_counterfactual;
  if (!proposal || response.factory_id!==route.factory_id || response.payload.artifact_type!=='rsi_engine_experiment_receipt' ||
      !response.refs.some(ref=>same(ref,row.selection_ref)) || !same(worker.request,job) ||
      !same(worker.managed,managed) || digest(worker.report_json)!==worker.report_sha256 ||
      selection.factory_id!==route.factory_id || selection.payload.artifact_type!=='rsi_matrix_selection' ||
      (decision?.decision_digest??decision?.decision_sha256)!==job.matrix.decision_sha256 ||
      !(decision.selected_candidate_ids?.includes(job.matrix.candidate_id) || decision.candidate_id===job.matrix.candidate_id))
    throw Error('Optimization evidence differs from the sealed native selection or worker response');
  const report=JSON.parse(worker.report_json);
  if (obs.speed!==report.tok_s || obs.parity!==(report.parity && report.stable) ||
      report.model_sha256!==job.subject.model_sha256 || report.workloads_sha256!==route.workloads_sha256)
    throw Error('Optimization measurement differs from verified native readback');
  return {row,release,report,receipt:returning.response_ref};
}

function profile({report,row,release,receipt}) {
  const cpu=report.cpu_profile, cuda=report.cuda_op_probe;
  return {job_id:row.job.job_id,request_id:release.request_id,report_sha256:release.observation.receipt_digest,
    receipt,uc6_sha256:release.uc6.junit_sha256,gpu_uuid:report.gpu_uuid,timing:report.timing,
    workloads_sha256:report.workloads_sha256,choices:row.job.matrix.choices,client_tok_s:report.tok_s,
    server_tok_s:report.server_tok_s??null,
    workloads:report.workloads??{},peak_vram_mib:report.peak_vram_mib??null,samples_sha256:report.samples_sha256??null,
    cpu:cpu?{status:cpu.status??null,method:cpu.method??null,sample_count:cpu.window_sample_count??null,
      unresolved:cpu.unresolved_count??null,saturated:cpu.saturated??null,hotspots:(cpu.hotspots??[]).slice(0,6).map(
        ({module,function:fn,samples,share})=>({module:module??null,function:fn??null,samples:samples??null,share:share??null}))}:null,
    cuda:cuda?{status:cuda.status??null,workload_id:cuda.workload_id??null,phase:cuda.phase??null,
      trace_sha256:cuda.trace_sha256??null,coverage:cuda.coverage??null,top_ops:(cuda.top_ops??[]).slice(0,6)}:null};
}

function optimizationLineage(transfers,confirmed,latest) {
  const byEnrollment=new Map(transfers.filter(row=>row.phase==='optimization')
    .map(row=>[row.successor.enrollment_sha256,row]));
  const chain=[], seen=new Set();
  const confirmationPin=confirmed.successor.enrollment_sha256;
  for (let current=latest;current;) {
    const pin=current.successor.enrollment_sha256;
    const authority=current.performance_optimization;
    const predecessor=current.previous.enrollment_sha256;
    if (seen.has(pin) || current.expires_at!==confirmed.expires_at ||
        current.candidate_revision!==confirmed.candidate_revision || !same(current.qualification_ref,confirmed.qualification_ref) ||
        !sha(current.matrix_approval_subject) || authority?.model_sha256!==confirmed.confirmation_amendment.model_sha256 ||
        authority.source_confirmation_enrollment_sha256!==confirmationPin ||
        (authority.continuation?.source_enrollment_sha256??confirmationPin)!==predecessor)
      throw Error('Optimization ancestry differs from the retained same-pack confirmation');
    seen.add(pin);
    chain.push(current);
    if (predecessor===confirmationPin) return chain.reverse();
    current=byEnrollment.get(predecessor);
  }
  throw Error('Optimization ancestry does not reach the original confirmation');
}

export function prepareStudyOptimization(store,source,factoryTaskHome,authorization,
    {operations=path.dirname(store.directory),prepareMatrix=nativePrepare,generateMenu=nativeGenerate}={}) {
  const {route,pin}=source, {factory_id,case_id,study_id}=route;
  const cap=route.performance_study, model=authorization?.model_sha256, continuation=authorization?.continuation;
  const originalPin=authorization?.source_confirmation_enrollment_sha256;
  if (!cap || Object.keys(authorization??{}).length!==(continuation?7:6) || !sha(model) ||
      !sha(originalPin) || !Number.isSafeInteger(authorization.max_jobs) || authorization.max_jobs<1 || authorization.max_jobs>(continuation?6:4) ||
      !text(authorization.approval_id) || !text(authorization.operator_id) || !text(authorization.decision_ref) ||
      !path.isAbsolute(factoryTaskHome) || path.basename(factoryTaskHome)!=='matrix-factory' ||
      (continuation ? route.performance_phase!=='optimization' ||
        originalPin!==route.performance_optimization?.source_confirmation_enrollment_sha256 ||
        model!==route.performance_optimization.model_sha256 || typeof continuation!=='object' ||
        Object.keys(continuation).length!==4 || continuation.source_enrollment_sha256!==pin ||
        !Number.isSafeInteger(continuation.previous_jobs) || continuation.previous_jobs<1 ||
        continuation.target_tok_s!==1000 ||
        !Array.isArray(continuation.axes) || continuation.axes.length>12 ||
        new Set(continuation.axes).size!==continuation.axes.length ||
        !continuation.axes.every(axis=>typeof axis==='string' && /^[a-z][a-z0-9_]{0,47}$/.test(axis)) :
        route.performance_phase!=='confirmation' || !route.confirmation_amendment || originalPin!==pin ||
        model!==route.confirmation_amendment.model_sha256))
    throw Error('Optimization requires the exact completed same-pack confirmation and a bounded human authorization');
  const all=type=>store.events({type}).filter(({payload})=>payload.factory_id===factory_id &&
    payload.case_id===case_id);
  const state=store.events({type:'controller_state'}).findLast(({payload})=>payload.factoryId===factory_id)?.payload;
  const budget=state?.budget;
  const transfers=store.events({type:'qualification_study_scope_transferred'}).map(({payload})=>payload).filter(row=>
    row.factory_id===factory_id && row.budget_id===budget?.id && row.successor.case_id===case_id && row.successor.id===study_id);
  const confirmed=transfers.findLast(row=>row.phase==='confirmation' && row.successor.enrollment_sha256===originalPin);
  const transfer=continuation?transfers.findLast(row=>row.phase==='optimization' && row.successor.enrollment_sha256===pin):confirmed;
  const candidate=route.prediction_context.generated_candidate;
  const order=continuation?confirmed?.confirmation_amendment?.order:route.performance_confirmation.order;
  if (!transfer || !same(budget.study_scope,{id:study_id,case_id,enrollment_sha256:pin}) ||
      confirmed?.confirmation_amendment?.model_sha256!==model ||
      !sha(candidate?.revision) || transfer.candidate_revision!==candidate.revision ||
      (continuation ? !same(transfer.performance_optimization,route.performance_optimization) ||
        transfer.matrix_approval_subject!==route.approval_subject ||
        transfer.expires_at!==budget.expires_at || confirmed.expires_at!==budget.expires_at ||
        confirmed.candidate_revision!==candidate.revision || !same(confirmed.qualification_ref,transfer.qualification_ref) ||
        factoryTaskHome===route.factory_task_home || transfers.some(row=>row.approval_id===authorization.approval_id ||
          row.decision_ref===authorization.decision_ref) :
        !same(confirmed.confirmation_amendment,route.confirmation_amendment) ||
        !same(route.performance_confirmation.policy,{method:'rsi_generated',revision:candidate.revision})))
    throw Error('Optimization must retain the exact active study grant and approved generated predictor');
  const chain=continuation?optimizationLineage(transfers,confirmed,transfer):[];
  const reservations=all('engine_qualification_reserved').filter(({payload})=>payload.study_id===study_id);
  const released=new Map(all('engine_qualification_released').map(event=>[event.payload.job_id,event]));
  const delivery=new Map(all('engine_qualification_delivery').map(event=>[event.payload.job_id,event]));
  const failed=new Map(all('engine_qualification_failed').map(event=>[event.payload.job_id,event]));
  const settledFailure=row=>{
    const terminal=failed.get(row.job.job_id)?.payload;
    if (!terminal || terminal.enrollment!==row.enrollment || terminal.number!==row.number ||
        terminal.physical_wave!==row.job.matrix.wave) return false;
    const proof=store.resolve(terminal.failure_ref);
    const failure=proof.payload.content;
    return proof.factory_id===factory_id && proof.payload.artifact_type==='rsi_engine_experiment_failure' &&
      proof.refs.some(ref=>same(ref,row.selection_ref)) && failure.case_id===case_id &&
      failure.job_id===row.job.job_id && failure.request_sha256===digest(row.job) &&
      failure.request_id===terminal.request_id && failure.state===terminal.state && Boolean(failure.terminal_message_id);
  };
  const confirms=reservations.filter(({payload})=>payload.enrollment===originalPin && payload.performance_phase==='confirmation');
  const optimized=reservations.filter(({payload})=>payload.performance_phase==='optimization');
  let cumulative=0;
  const correctTranches=chain.every(scope=>{
    const jobs=optimized.filter(({payload})=>payload.enrollment===scope.successor.enrollment_sha256);
    const authority=scope.performance_optimization;
    const matches=(authority.continuation?.previous_jobs??0)===cumulative &&
      jobs.length>0 && jobs.length<=authority.max_jobs && jobs.every(({payload})=>payload.job.subject.model_sha256===model);
    cumulative+=jobs.length;
    return matches;
  });
  if (!correctTranches || cumulative!==optimized.length || optimized.length!==(continuation?.previous_jobs??0) ||
      reservations.length!==cap.max_lab_jobs+optimized.length || new Set(reservations.map(row=>row.payload.job.job_id)).size!==reservations.length ||
      reservations.filter(row=>row.payload.performance_phase==='search').length!==cap.search_job_limit ||
      confirms.length!==cap.confirmation_jobs || confirms.length!==4 ||
      !same(confirms.map(row=>row.payload.confirmation?.arm),order) ||
      reservations.some(({payload:row})=>!released.has(row.job.job_id) && !settledFailure(row)))
    throw Error('Optimization requires all prior search and four ABBA reservations to be settled');
  const root=realpathSync(path.join(operations,'managed-evidence'));
  const verified=entry=>{
    const id=entry.payload.job.job_id;
    const observed=released.get(id), response=delivery.get(id);
    if (!observed || !response) throw Error('Optimization requires a native delivery and UC6 evidence for each confirmed report');
    return nativeRelease(store,root,route,entry,observed,response);
  };
  const repeats=confirms.map(verified);
  if (repeats.some(({row,report},i)=>row.job.subject.model_sha256!==model || report.model_sha256!==model ||
      row.confirmation.ordinal!==i+1 || report.timing!=='client_stream' ||
      report.gpu_uuid!==repeats[0].report.gpu_uuid || row.comparison_digest!==repeats[0].row.comparison_digest))
    throw Error('Confirmation repeats do not share the exact Q2 pack, GPU and native timing protocol');
  const arms=['control','candidate'].map(arm=>{
    const row=repeats.filter(x=>x.row.confirmation.arm===arm);
    const passing=row.length===2 && row.every(x=>x.release.observation.parity===true);
    return {arm,passing,tok_s:row.map(x=>x.release.observation.speed),
      mean:row.reduce((total,x)=>total+x.release.observation.speed,0)/row.length,rows:row};
  });
  const winner=arms.filter(x=>x.passing).sort((a,b)=>b.mean-a.mean)[0];
  if (!winner) throw Error('No parity and stability passing confirmed Q2 incumbent is available');
  const baseline=winner.rows.at(-1);
  if (continuation && (!same(profile(baseline),route.optimization_evidence?.baseline) ||
      !same(route.selection.parent_winner,baseline.row.job.matrix.choices) ||
      !same(route.selection.expected_anchor,baseline.row.job.matrix.choices) || route.selection.dimension_shape.D!==1))
    throw Error('Continuation changed the original verified Q2 confirmation anchor');
  const priorOptimization=optimized.filter(({payload})=>released.has(payload.job.job_id)).map(verified);
  if (priorOptimization.some(({row,report})=>row.job.subject.model_sha256!==model ||
      report.timing!==baseline.report.timing || report.gpu_uuid!==baseline.report.gpu_uuid ||
      row.comparison_digest!==baseline.row.comparison_digest))
    throw Error('Continuation requires prior verified optimization on this exact Q2 comparison');
  const seed=continuation
    ? priorOptimization.filter(row=>row.row.enrollment===pin && row.release.observation.parity===true)
      .sort((a,b)=>b.release.observation.speed-a.release.observation.speed)[0]?.release
    : baseline.release;
  if (!seed) throw Error('No passing verified direct optimization release can seed the continuation');
  const historical=route.prediction_context.history;
  const known=new Set(historical.map(obs=>obs.candidate.id));
  const evidenceRows=reservations.filter(({payload})=>payload.performance_phase==='search' &&
    payload.performance_stage!=='reference' && released.has(payload.job.job_id)).map(verified);
  const measured=[...evidenceRows,...priorOptimization.filter(row=>!row.row.confirmation)].map(({row,release})=>
    ({seq:released.get(row.job.job_id).seq,observation:release.observation}));
  const measuredIds=new Set(measured.map(({observation})=>observation.candidate.id));
  const unavailable=optimized.flatMap(({payload:row})=>{
    const terminal=failed.get(row.job.job_id);
    if (!terminal || released.has(row.job.job_id) || row.confirmation ||
        measuredIds.has(row.job.matrix.candidate_id)) return [];
    if (row.candidate?.id!==row.job.matrix.candidate_id || row.candidate.digest!==row.job.matrix.candidate_sha256 ||
        row.comparison_digest!==baseline.row.comparison_digest)
      throw Error('Failed optimization candidate differs from its verified reservation');
    return [{seq:terminal.seq,observation:{candidate:row.candidate,comparison_digest:row.comparison_digest,
      receipt_digest:terminal.payload.failure_ref.sha256,status:'missing_measurement',speed:null,parity:null}}];
  });
  const additional=[...measured,...unavailable].sort((a,b)=>a.seq-b.seq).flatMap(({observation})=>{
    const id=observation.candidate.id;
    if (known.has(id)) return [];
    known.add(id);
    return [observation];
  });
  const bindings=route.bindings.filter(row=>row.subject.model_sha256===model);
  const q2=new Set(bindings.map(row=>row.choices.data));
  if (!bindings.length || q2.size!==1 || !q2.has(baseline.row.job.matrix.choices.data))
    throw Error('Existing sealed worker catalogue cannot bind the confirmed Q2 control');
  const campaign='optimization-'+digest([pin,authorization]).slice(0,32);
  const prediction_context={...route.prediction_context,campaign_id:campaign,scope:campaign,
    database:path.join(path.dirname(factoryTaskHome),'matrix.sqlite'),boundary_number:1,
    approval_start_boundary:1,approval_end_boundary:authorization.max_jobs,max_new_dispatch:authorization.max_jobs,
    history:[...historical,...additional]};
  const expansion=continuation?.axes.length>0 ? expandRuntime(route,baseline.row.job.recipe,continuation.axes,generateMenu) : null;
  const selection=continuation && !expansion ? route.selection : {...route.selection,...(expansion&&{slots:expansion.slots}),
    dimension_shape:{...route.selection.dimension_shape,D:1,...(expansion&&{R:expansion.width})},
    parent_winner:baseline.row.job.matrix.choices,expected_anchor:baseline.row.job.matrix.choices};
  const request={action:'prepare',prediction_context,selection:{...selection,wave_id:campaign+'-wave-1'}};
  const preview=prepareMatrix(request), boundary=preview.cdr_report?.prediction?.boundary;
  if (!preview.verification?.done || !same(preview.policy,route.prediction_context.expected_policy) ||
      !sha(preview.subject_sha256) || !sha(preview.snapshot_sha256) || !Array.isArray(boundary?.menu) ||
      (continuation && (preview.subject_sha256===route.approval_subject ||
        boundary.menu.some(row=>!row.anchor && known.has(row.candidate.id)))) ||
      !boundary.menu.some(row=>!row.anchor && !known.has(row.candidate.id) &&
        (!expansion || expansion.added.has(row.choices[route.runtime_slot]))) ||
      boundary.menu.some(row=>!q2.has(row.choices.data) ||
        !row.sealed_options.some(option=>option.dimension==='D' && option.identity.pack_sha256===model)))
    throw Error('Native optimization preflight must keep the approved policy and only untried eligible Q2 subjects');
  const evidence={history_count:prediction_context.history.length,history_sha256:digest(prediction_context.history),
    arms:arms.map(({rows,...arm})=>({...arm,measurements:rows.map(profile)})),
    baseline:profile(baseline),first_snapshot_sha256:preview.snapshot_sha256,
    ...(continuation&&{prior_optimization:priorOptimization.map(profile),added_runtimes:expansion?[...expansion.added]:[]}),
    unseen_menu_rows:boundary.menu.filter(row=>!row.anchor && !known.has(row.candidate.id)).length};
  const capabilities={...route.capabilities};
  if (!continuation && capabilities.source?.directory) capabilities.source={...capabilities.source,
    directory:path.join(path.dirname(capabilities.source.directory),campaign)};
  const allowed_actions=['predict','profile','retrieve_evidence'];
  if (capabilities.source) allowed_actions.push('source','cc_create');
  if (capabilities.cc_routes?.length) {
    if (!allowed_actions.includes('cc_create')) allowed_actions.push('cc_create');
    allowed_actions.push('cc_repair');
  }
  if (capabilities.component?.scheduler) allowed_actions.push('scheduler_change');
  if (capabilities.component?.planner) allowed_actions.push('planner_change');
  const optimization={...route,performance_phase:'optimization',performance_optimization:authorization,
    max_jobs:authorization.max_jobs,factory_task_home:factoryTaskHome,bindings,selection,prediction_context,
    ...(expansion&&{runtime_options:expansion.runtime_options}),approval_subject:preview.subject_sha256,seed:{request_id:seed.request_id,report_sha256:seed.observation.receipt_digest},
    allowed_actions:continuation?route.allowed_actions:allowed_actions,capabilities,optimization_evidence:evidence,
    objective:continuation
      ? 'Use the approved Q2 runtime menu. Stop after the first correct, stable client-stream result strictly above '+
        continuation.target_tok_s+' tokens/s. This continuation does not budget a separate repeat. A success is for subsequent standard paired Lab confirmation. A newly qualified source or policy needs separate approval before use.'
      : 'Improve measured end-to-end client decode for this exact Q2 pack using the retained confirmation, native counters and approved worker choices. Choose an evidence-based next action and use matched native verification for gains. A newly qualified source or capability revision needs separate approval before use.'};
  for (const key of ['confirmation_amendment','confirmation_followthrough','performance_confirmation',
    'performance_native_counterfactual','fixed_control']) delete optimization[key];
  return {optimization,evidence,transfer,budget};
}

function main([operations,sourceFile,dest,authorizationFile]) {
  if (!authorizationFile) throw Error('Usage: prepare-study-optimization.mjs OPERATIONS PREDECESSOR_ENROLLMENT NEW_OUTPUT_DIRECTORY AUTHORIZATION_JSON');
  const directory=path.resolve(dest), source=qualificationRoute(sourceFile);
  const authorization=JSON.parse(readFileSync(authorizationFile,'utf8'));
  const store=new Store(path.join(operations,'controller'),{readOnly:true});
  let prepared;
  try {
    store.db.exec('BEGIN');
    store.verifyJournal();
    prepared=prepareStudyOptimization(store,source,path.join(directory,'matrix-factory'),authorization,{operations});
  } finally {store.close();}
  mkdirSync(directory,{mode:0o700});
  const write=(name,value)=>writeFileSync(path.join(directory,name),JSON.stringify(value,null,2)+'\n',{flag:'wx',mode:0o600});
  write('enrollment-for-review.json',prepared.optimization);
  const review={status:'review_required',previous_enrollment_sha256:source.pin,
    successor_enrollment_sha256:digest(readFileSync(path.join(directory,'enrollment-for-review.json'))),
    approval_subject:prepared.optimization.approval_subject,policy:prepared.optimization.prediction_context.expected_policy,
    budget_id:prepared.budget.id,expires_at:prepared.budget.expires_at,
    qualification_ref:prepared.transfer.qualification_ref,candidate_revision:prepared.transfer.candidate_revision,
    performance_optimization:authorization,evidence:prepared.evidence};
  write('review.json',review);
  console.log(JSON.stringify(review));
}
if (process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  try {main(process.argv.slice(2));}
  catch(error) {console.error(error.message);process.exitCode=1;}
}
