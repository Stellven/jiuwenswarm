// Operate the standard daemon with an isolated observer and exercise one durable QA restart.
import {spawn} from 'node:child_process';
import {once} from 'node:events';
import {readFileSync} from 'node:fs';
import path from 'node:path';
import {setTimeout as delay} from 'node:timers/promises';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {withQualificationObserver} from './managed-cockpit.mjs';
import {standardLabCandidate} from './optimization-choices.mjs';
import {inspectSources} from '../rsi/inspect/index.js';
import {createRecord,digest} from '../rsi/records/index.js';
import {verifyQualificationReadiness} from './orchestrator.mjs';
import {qualificationRecoveryRevision,qualificationRoute,recoverSettledInvestigation,startEngineQualification} from './qualification-wave.mjs';
import {openWorkspace,operationsDirectory} from './workspace.mjs';

const daemonFile=fileURLToPath(new URL('./orchestrator.mjs',import.meta.url));
async function stop(child) {
  if (!child || child.exitCode!==null || child.signalCode!==null) return;
  const exited=once(child,'exit');
  child.kill('SIGTERM');
  await exited;
}
function publicState(directory) {
  try {return JSON.parse(readFileSync(path.join(directory,'orchestrator','status.json'),'utf8'));}
  catch(error) {if (error.code!=='ENOENT') throw error;return {};}
}

async function mapQualificationSources(c,config) {
  const factoryPath=fileURLToPath(new URL('../../../',import.meta.url)).replace(/\/$/,'');
  const configured=config.profile.onboarding.included_paths;
  const paths=['jiuwenswarm/factory/matrix_prediction.py','jiuwenswarm/factory/matrix_discovery.py',
    'jiuwenswarm/factory/matrix_program.py','jiuwenswarm/factory/managed_engine_experiment.py',
    'packages/software-factory-rsi/operations/trial-model.mjs','packages/software-factory-rsi/operations/capability-strategy.mjs',
    'packages/software-factory-rsi/operations/planner-admission.mjs','packages/software-factory-rsi/integrations/m2/planner_trial.py',
    'jiuwenswarm/factory/engine_experiment_lab.py','packages/software-factory-rsi/operations/qualification-wave.mjs',
    'packages/software-factory-rsi/operations/case-thread.mjs','jiuwenswarm/factory/scheduler_direct.py']
    .filter(name=>!configured || configured.some(root=>name===root || name.startsWith(root+'/')));
  if(!paths.length) throw Error('The configured Factory source scope does not include the qualifying components');
  const profile={...config.profile,onboarding:{...config.profile.onboarding,included_paths:paths}};
  const old=c.store.events({type:'map_published'}).at(-1)?.payload.ref;
  const prior=old && c.store.resolve(old).payload;
  const map=await inspectSources({factoryPath,profile,previous:prior});
  if(map.partial || !map.sources.length) throw Error('Unable to map qualified sources in the current private Factory checkout');
  c.store.transaction(()=>{
    if(config.factoryPath!==factoryPath)
      c.store.appendEvent('workspace_config',{...config,factoryPath});
    if(prior?.factory_path===factoryPath && digest(prior.sources)===digest(map.sources)) return;
    const ref=c.store.put(createRecord({kind:'factory_map_snapshot',factory_id:c.factoryId,
      producer:{role:'orchestrator',skills:[],models:[]},payload:map,refs:old?[old]:[]}));
    c.store.appendEvent('map_published',{ref});
  });
}

// Status is a wake-up signal. Return only the private journal's result for
// this enrollment and exact case. A trial never satisfies a measured wave.
export function qualificationTrial(c,{route,pin},state) {
  const construction=route.performance_phase==='optimization' && state.status==='awaiting_activation' &&
    ['source','cc_create'].includes(state.action);
  if (state.trial_enrollment!==pin || (!construction && !['prediction_cc','planner_change'].includes(state.action)) ||
      !route.allowed_actions.includes(state.action) || !state.request_ref) return null;
  const request=c.store.resolve(state.request_ref),body=request.payload.content;
  const source=c.store.resolve(body.evidence_ref);
  const enrollment=source.payload.content.qualification?.enrollment;
  if (request.factory_id!==c.factoryId || source.factory_id!==c.factoryId || route.factory_id!==c.factoryId ||
      request.payload.artifact_type!=='rsi_capability_requested' || body.case_id!==route.case_id ||
      body.action!==state.action || enrollment!==pin || body.report_sha256!==source.payload.content.report_sha256)
    throw Error('Trial request differs from the current qualification');
  const outcome={case_id:route.case_id,action:state.action,enrollment:pin,request_ref:state.request_ref};
  if (!state.result_ref) return {...outcome,status:'trial_pending',reason:state.state};
  const record=c.store.resolve(state.result_ref),data=record.payload.content;
  if (record.factory_id!==c.factoryId || record.payload.artifact_type!=='rsi_capability_result' ||
      digest(record.refs[0])!==digest(state.request_ref) || data.action!==body.action ||
      data.case_id!==body.case_id || data.result.status!==state.status)
    throw Error('Trial result differs from the enrolled request');
  const status=['verified','qualified_for_isolated_trial','awaiting_activation'].includes(data.result.status)?'trial_review':'trial_rejected';
  return {...outcome,status,result_ref:state.result_ref,trial:data.result};
}

// An exact scope transfer continues the same study's demonstrated recovery.
export function qualificationRecovery(c,route,pin) {
  const scoped=row=>row.factory_id===c.factoryId && row.case_id===route.case_id;
  const eligible=new Set([pin]);
  if (route.study_id) {
    const budget_id=c.status().budget?.id;
    const transfers=c.store.events({type:'qualification_study_scope_transferred'}).map(row=>row.payload)
      .filter(row=>row.factory_id===c.factoryId && row.budget_id===budget_id &&
        row.successor.id===route.study_id && row.successor.case_id===route.case_id);
    for (const row of transfers.reverse()) if (eligible.has(row.successor.enrollment_sha256))
      eligible.add(row.previous.enrollment_sha256);
  }
  const starts=c.store.events({type:'engine_qualification_started'}).filter(({payload})=>scoped(payload));
  const replies=c.store.events({type:'case_qa_reply'}).filter(({payload})=>scoped(payload));
  for (const {seq,payload} of c.store.events({type:'engine_qualification_qa_restart'}).toReversed()) {
    if (!scoped(payload) || !eligible.has(payload.enrollment) ||
        !starts.some(start=>start.seq<seq && start.payload.enrollment===payload.enrollment &&
          (payload.enrollment===pin || start.payload.study_id===route.study_id))) continue;
    const reply=replies.find(row=>row.seq>seq && row.payload.key===payload.key)?.payload;
    if (!reply) continue;
    const receipt=c.store.resolve(reply.ref);
    const evidence=receipt.payload.content;
    if (receipt.factory_id!==c.factoryId || receipt.payload.artifact_type!=='case_qa_receipt' ||
        evidence.case_id!==route.case_id || evidence.key!==payload.key || evidence.report_sha256!==payload.report_sha256)
      throw Error('QA restart receipt differs from the verified case and report');
    return {request_key:reply.key,resume_key:reply.resume_key,qa:reply.ref,enrollment:payload.enrollment};
  }
  return null;
}

export async function qualify(directory,file) {
  const {route,pin}=qualificationRoute(file);
  const {controller:c,config}=openWorkspace(directory);
  let child;
  const shutdown=()=>child?.kill('SIGTERM');
  process.on('SIGTERM',shutdown);
  process.on('SIGINT',shutdown);
  try {
    const scope={id:route.study_id,case_id:route.case_id,enrollment_sha256:pin};
    if (typeof c.allowsStudyScope==='function' && !c.allowsStudyScope(scope))
      throw Error('Qualification differs from the controller study scope');
    await mapQualificationSources(c,config);
    const initial=startEngineQualification(c,file,{directory});
    recoverSettledInvestigation(c,route,qualificationRecoveryRevision(),pin);
    const since=c.store.db.prepare('SELECT seq FROM events WHERE id=?').get('matrix-qualification-start/'+pin).seq;
    const recent=(type)=>c.store.db.prepare('SELECT payload FROM events WHERE seq>? AND type=? ORDER BY seq')
      .all(since,type).map(row=>JSON.parse(row.payload)).filter(row=>row.factory_id===c.factoryId && row.case_id===route.case_id);
    const recoveryKey='qualification-qa-restart/'+pin;
    const recovered=()=>c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(recoveryKey);
    return await withQualificationObserver(directory,route.factory_home,c,async instances=>{
      const deadline=Date.now()+35_000;
      for (;;) {
        try {c.store.transaction(()=>verifyQualificationReadiness(c,directory));break;}
        catch(error) {
          if(Date.now()>=deadline || !String(error.message).includes('Warmup is waiting for fresh')) throw error;
          await delay(800);
        }
      }
      let childStartedAt;
      const start=()=>{
        childStartedAt=Date.now();
        return spawn(process.execPath,[daemonFile,'daemon'],{stdio:['ignore','inherit','inherit'],env:{
          ...process.env,RSI_OPERATIONS_DIR:directory,RSI_STUDIO_INSTANCES:instances,RSI_ENGINE_QUALIFICATION_ENROLLMENT:file}});
      };
      child=start();
      while (child.exitCode===null && child.signalCode===null) {
        const state=publicState(directory);
        const [wait]=recent('case_qa_wait').filter(row=>!c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get('case-qa-reply/'+row.key));
        if(wait && !recovered() && !qualificationRecovery(c,route,pin) && state.state==='Waiting for QA.') {
          // The daemon publishes this state after settling the model call, before its next tick.
          const old=child.pid;
          await stop(child);
          child=start();
          c.store.appendEvent('engine_qualification_qa_restart',{factory_id:c.factoryId,case_id:route.case_id,
            enrollment:pin,key:wait.key,report_sha256:wait.report_sha256,previous_pid:old,new_pid:child.pid,
            at:new Date(c.now()).toISOString()},{id:recoveryKey});
        }
        const waves=recent('engine_qualification_released').filter(row=>row.enrollment===pin);
        const trial=qualificationTrial(c,{route,pin},state);
        if (trial) return {...trial,completed_waves:waves.length,requested_waves:route.max_jobs};
        const failed=recent('engine_qualification_failed').filter(row=>row.enrollment===pin);
        const reserved=recent('engine_qualification_reserved').filter(row=>row.enrollment===pin);
        const settled=new Set([...waves,...failed].map(row=>row.job_id));
        const phaseEnded=(reserved.length>=route.max_jobs ||
          (state.done===true && state.qualification_enrollment===pin &&
            (route.performance_phase!=='optimization' || Date.parse(state.at)>=childStartedAt))) &&
          reserved.every(row=>settled.has(row.job.job_id));
        if(waves.length===route.max_jobs || phaseEnded) {
          const recovery=qualificationRecovery(c,route,pin);
          if(!recovery) throw Error('Campaign completed without a verified QA daemon restart and reply');
          const candidate=standardLabCandidate(route,waves);
          const repeated=route.performance_phase==='optimization' && waves.find(row=>
            row.confirmation?.arm==='optimization-repeat' && row.observation.parity && row.observation.speed>=1000 &&
            waves.some(parent=>parent.job_id===row.confirmation.source_job_id &&
              parent.observation.parity && parent.observation.speed>=1000));
          return {case_id:initial.case_id,policy:route.prediction_context.expected_policy,
            ...(candidate && {standard_lab_candidate:{job_id:candidate.job_id,
              report_sha256:candidate.observation.receipt_digest,request_id:candidate.request_id}}),
            ...(route.performance_phase==='optimization' && {status:candidate?'standard_lab_ready':repeated?'optimization_target_confirmed'
              :state.status==='optimization_menu_exhausted'?'optimization_menu_exhausted':'optimization_completed',
              ...(state.status==='optimization_menu_exhausted' && {reason:state.reason}),
              ...(repeated && {target_repeat_report_sha256:repeated.observation.receipt_digest})}),
            recovery,requested_waves:route.max_jobs,completed_waves:waves.length,
            physical_reservations:reserved.length,
            ...(failed.length && {failed_attempts:failed.map(row=>({job_id:row.job_id,number:row.number,
              physical_wave:row.physical_wave,request_id:row.request_id,reason_ref:row.failure_ref}))}),
            waves:waves.map(row=>({number:row.number,physical_wave:row.physical_wave??row.number,request_id:row.request_id,job_id:row.job_id,
              report_sha256:row.observation.receipt_digest,proposal_ref:row.proposal_ref,uc6:row.uc6,
              ...(route.performance_phase==='optimization' && {tok_s:row.observation.speed,parity:row.observation.parity}),
              ...(row.confirmation && {confirmation:row.confirmation})}))};
        }
        await delay(800);
      }
      throw Error('Private standard daemon stopped before the campaign finished');
    });
  } finally {
    await stop(child);
    c.store.close();
    process.off('SIGTERM',shutdown);
    process.off('SIGINT',shutdown);
  }
}
if (process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  const file=process.env.RSI_ENGINE_QUALIFICATION_ENROLLMENT;
  if(!file) throw Error('Set RSI_ENGINE_QUALIFICATION_ENROLLMENT to the approved campaign enrollment');
  const result=await qualify(operationsDirectory(),file);
  console.log(JSON.stringify(result));
  if (result.trial || result.status==='trial_pending') process.exitCode=2;
}
