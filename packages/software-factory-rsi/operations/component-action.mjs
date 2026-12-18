// Use only the Host call bound to this run. Neither a model-provided component
// name nor a Scheduler function name is a capsule repair destination.
import {realpathSync} from 'node:fs';
import {artifact} from '../integrations/m2/assess.js';
import {ccAction, sendDiagnosisProposal} from './cc-handoff.mjs';
import {finalizationReplay} from './scheduler-change.mjs';
import {openRepair} from './repair-cases.mjs';
import {correctionEvidence,defects} from './planner-admission.mjs';

export function ccRouteForFinding(routes,request,mode,attribution) {
  if (mode!=='Autonomous' || attribution?.owner!=='cc') return null;
  return routes.find(route=>route.run_id===request.run_id);
}

export function executedCapsule(packet,diagnosis,route) {
  if (!route || packet.gap || packet.repository?.gap || packet.run_id!==route.run_id || diagnosis.owner!=='cc' ||
      finalizationReplay(packet)) return null;
  const calls=packet.run.filter(row=>row.kind==='capsule_call_output' && diagnosis.citations.includes(row.id));
  if (calls.length!==1) return null;
  const call=calls[0];
  if (call.node_id!==route.node_id || call.host_record!=='observation/'+route.finding_id ||
      !/^[a-f0-9]{64}$/.test(call.release)) return null;
  const action=ccAction({mode:'indirect',cc:call.producer,why:diagnosis.finding},route);
  if (!action?.cc) return null;
  return {...action,parent_release:call.release};
}

export async function submitComponentRepair(c,config,settings,runId,finding,routes) {
  const record=c.store.resolve(finding);
  const body=record.payload.content;
  if (record.factory_id!==c.factoryId || record.visibility!=='development' ||
      record.payload.artifact_type!=='scheduler_component_diagnosis' ||
      body.run_id!==runId || !settings.component_sources?.[runId] ||
      body.revision!==settings.component_sources[runId].revision)
    throw Error('Component receipt is outside the enrolled run');
  if (body.diagnosis.owner!=='cc') return;
  const mode=c.store.events({type:'orchestration_mode'}).filter(e=>e.payload.factory_id===c.factoryId).at(-1);
  const route=ccRouteForFinding(routes,body,mode?.payload.mode,body.diagnosis);
  if (!route) throw Error('Missing enrolled CC destination for component diagnosis');
  const active=()=>{
    const state=c.refresh();
    const mode=c.store.events({type:'orchestration_mode'}).filter(e=>e.payload.factory_id===c.factoryId).at(-1);
    return mode?.payload.mode==='Autonomous' && state.level!=='A0' &&
      state.readiness.read_runs?.status==='verified' && state.budget?.autonomy_level_ceiling!=='A0' &&
      Date.parse(state.budget?.expires_at)>c.now() && state.budget.tokens>state.budget.spent.tokens &&
      !c.store.events({type:'scheduler_change_requested'}).some(e=>e.payload.run_id===runId);
  };
  if (!active()) throw Error('No active autonomous CC authority for this finding');
  for await (const defect of defects(settings)) {
    if (defect.run_id!==runId || realpathSync(route.home)!==realpathSync(defect.home)) continue;
    const packet=await correctionEvidence(settings,c,config,defect);
    const action=executedCapsule(packet,body.diagnosis,route);
    if (!action || body.plan_record_sha256!==(packet.plan_record_sha256??null) ||
        body.correction_id!==(packet.correction_id??null))
      throw Error('Diagnosis no longer matches one executed capsule and Factory finding');
    const ref=c.store.transaction(()=>{
      if (!active()) throw Error('CC authorization changed');
      const advisory=artifact(c,'rsi_diagnosis_advisory',{summary:body.diagnosis.finding,
        attribution:body.diagnosis,cc_request:action},[finding],'orchestrator');
      if (openRepair(c,route,advisory,{source_ref:finding}).next==='stopped') throw Error('Repair stopped');
      const id='cc-diagnosis-ready/'+advisory.sha256;
      if (!c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get(id))
        c.store.appendEvent('rsi_cc_diagnosis_ready',{factory_id:c.factoryId,run_id:runId,ref:advisory},{id});
      return advisory;
    });
    await sendDiagnosisProposal(c,[route],undefined,active,ref);
    const row=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get('cc-diagnosis-sent/'+ref.sha256);
    return {ref,proposal_id:row?JSON.parse(row.payload).proposal_id:null,status:row?'submitted':'pending'};
  }
  throw Error('CC destination lacks a matching handoff');
}
