// A host opens one approved planning boundary at a time. The Lab transport and
// Cockpit remain outside the selector. Reopening the same grant resumes its job.
import {digest} from '../rsi/records/index.js';
import {priorWaves} from './engine-history.mjs';
import {checkAdmission,waveDecision} from './engine-waves.mjs';
import {compilePlan,verifyMenu} from './engine-planning.mjs';
import {openPrediction} from './live-prediction.mjs';

function read(c,id) {
  const row=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  return row && JSON.parse(row.payload);
}

export function predictionJob(route,latest,history,wave,decision) {
  const {request_id,decision_digest,snapshot_digest,policy,recipe}=decision;
  if (history.some(row=>digest(row.recipe)===digest(recipe)))
    throw Error('Scheduler prediction repeated an observed recipe');
  const packet={
    schema:'rsi.engine-experiment/2',case_id:route.case_id,factory_id:route.factory_id,
    config_sha256:route.config_sha256,proposal_sha256:route.proposal_sha256,
    parent_report_sha256:latest,recipe,
    cross_run_decision:{...waveDecision(history,wave,recipe),
      prediction:{request_id,decision_digest,snapshot_digest,policy}},
  };
  return {...packet,job_id:digest(packet)};
}

function prepare(c,enrollment) {
  const latest=c.store.db.prepare(`SELECT payload FROM events WHERE type='engine_improvement_requested'
    AND json_extract(payload,'$.case_id')=? AND json_extract(payload,'$.factory_id')=?
    ORDER BY seq DESC LIMIT 1`).get(enrollment.case_id,c.factoryId);
  const request=latest && JSON.parse(latest.payload);
  const proposal=request && read(c,'engine-improvement-result/'+request.key);
  if (!proposal || proposal.ref?.sha256!==enrollment.proposal_sha256 ||
      proposal.case_id!==enrollment.case_id || proposal.factory_id!==c.factoryId ||
      proposal.report_sha256!==request.report_sha256 ||
      digest(c.store.resolve(proposal.ref).payload.content.improvement)!==digest(proposal.proposal))
    throw Error('Prediction requires the current verified proposal');
  const {wave_history:history,wave}=priorWaves(c,enrollment,request);
  verifyMenu(enrollment,history);
  const {eligible,summary}=compilePlan(enrollment,history,proposal);
  if (!eligible.length) throw Error('No untested eligible configurations remain');
  const route={...enrollment,adaptive:{planning:summary},prediction:{...enrollment.prediction,recipes:eligible}};
  return {route,history,wave:wave+1,latest:request.report_sha256,proposal};
}

export async function openRuntimeWave(c,enrollment,{authorized,invoke}={}) {
  const allowed=()=>authorized?.(enrollment)===true;
  if (!allowed() || !enrollment.cross_run || !enrollment.managed || enrollment.source_candidate ||
      enrollment.factory_id!==c.factoryId || enrollment.max_jobs!==1)
    throw Error('Expected authorization for one managed prediction wave');
  const pin=digest(enrollment);
  const id='engine-runtime-wave/'+pin;
  const previous=read(c,id);
  const prepared=previous??prepare(c,enrollment);
  const {route,history,wave,latest,proposal}=prepared;
  const api=await openPrediction(c,route,pin,()=>({history,proposal}),invoke);
  if (!previous) {
    if (!allowed()) throw Error('Prediction authorization changed');
    const decision=await api.reserve(0);
    const job=predictionJob(route,latest,history,wave,decision);
    c.store.transaction(()=>{
      if (!allowed()) throw Error('Prediction authorization changed');
      const existing=read(c,id);
      if (existing) {
        if (existing.job.job_id!==job.job_id) throw Error('Conflicting prediction reservation');
        return;
      }
      c.store.appendEvent('engine_prediction_reserved',{factory_id:c.factoryId,case_id:route.case_id,
        pin,decision,job_id:job.job_id},{id:'engine-prediction-reserved/'+job.job_id});
      c.store.appendEvent('engine_runtime_wave',{factory_id:c.factoryId,case_id:route.case_id,
        route,job},{id});
    });
  }
  const {job}=read(c,id);
  const {job_id,...packet}=job;
  if (digest(packet)!==job_id || job.factory_id!==c.factoryId || job.case_id!==route.case_id)
    throw Error('Stored prediction job is inconsistent with the enrolled case');
  const recorded=()=>read(c,'engine-prediction-recorded/'+job.job_id);
  return {
    job,completed:Boolean(recorded()),planning:route.adaptive.planning,
    async release(delivery) {
      if (delivery.job_id!==job.job_id) throw Error('Delivery differs from the reserved job');
      const received=read(c,'engine-experiment-received/'+job.job_id);
      if (!received || received.factory_id!==c.factoryId || received.report_sha256!==delivery.report_sha256)
        throw Error('Missing matching Factory measurement');
      const proof=read(c,'managed-wave-verified/'+job.job_id);
      if (!proof || proof.factory_id!==c.factoryId || proof.case_id!==route.case_id ||
          proof.request_id!==delivery.request_id || proof.report_sha256!==delivery.report_sha256)
        throw Error('Missing verified UC6 evidence for this case');
      checkAdmission(job,received.scheduler);
      await api.release(delivery);
      return recorded();
    }
  };
}
