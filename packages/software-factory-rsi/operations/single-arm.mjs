import {digest,createRecord} from '../rsi/records/index.js';
import {opportunityMetric,measuredMetric} from '../integrations/m2/ttft.js';

const hash=value=>typeof value==='string' && /^[0-9a-f]{64}$/.test(value);
const exists=(c,id)=>Boolean(c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get(id));
const now=c=>new Date(c.now()).toISOString();
const event=(c,type,id,payload)=>c.store.appendEvent(type,{...payload,factory_id:c.factoryId,at:now(c)},{id});
const put=(c,type,content,refs=[])=>c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,refs,
  producer:{role:'orchestrator',models:[],skills:[]},payload:{artifact_type:type,content}}));

export function singleArmMeasurements(request) {
  const plan=request.comparison_plan,report=request.report,arms=Object.keys(request.arms);
  const metric=plan?.primary,definition=plan?.metrics?.[metric];
  const semantics=opportunityMetric(metric,definition?.unit);
  if (!semantics || definition.better!==semantics.direction || arms.length!==1 || !request.admitted_release_digest ||
      report.outcome!=='completed' || report.not_run.length || report.setup?.deviations?.length ||
      report.checks.some(c=>c.verdict!=='pass')) return [];
  const arm=arms[0], declared=plan.arms?.find(a=>a.id===arm);
  if (declared && !['baseline','reference','candidate','combined'].includes(declared.role)) return [];
  for (const test of plan.tests.filter(test=>test.check && test.arms?.includes(arm))) {
    const checks=report.checks.filter(row=>row.test_id===test.id && row.check===test.check && (row.arm==null || row.arm===arm));
    if (checks.length!==1 || checks[0].verdict!=='pass') return [];
  }
  const baseline=['baseline','reference'].includes(declared?.role);
  // Run times identify the observation, while the remaining setup describes its conditions.
  const comparisonSetup={...report.setup};
  delete comparisonSetup.started_at;
  delete comparisonSetup.ended_at;
  const results=[];
  for (const row of report.results) {
    if (row.arm!==arm || row.metric!==metric || row.unit!==semantics.unit) continue;
    const test=plan.tests.find(t=>t.id===row.test_id && t.arms?.includes(arm) && t.measure?.includes(metric));
    if (!test || (test.requests?.length && !test.requests.includes(row.request))) continue;
    const workload=row.request??null;
    if (report.results.filter(other=>other.arm===arm && other.metric===metric && other.test_id===test.id &&
      (other.request??null)===workload).length!==1) continue;
    let value;
    try {value=measuredMetric(row,semantics,{},metric).value;} catch {continue;}
    const goal=Number.isFinite(definition.target)?definition.target:null;
    if (!baseline && goal!==null && (semantics.direction==='higher'?value>=goal:value<=goal)) continue;
    const scope=hash(plan.scope_sha256) && report.setup?.profile && report.setup.profile===request.lab_profile && report.lab?.name ? digest([
      plan.scope_sha256,request.lab_profile,comparisonSetup,report.lab,metric,definition.unit,definition.how??null,
      semantics.boundary,test.id,workload,report.admitted_pack_sha256??null,report.admitted_workload_sha256??null]) : null;
    results.push({role:baseline?'baseline':'observed',metric,unit:semantics.unit,goal,value,workload,
      profile:request.lab_profile??null,...(report.setup && {setup:report.setup}),test_id:test.id,arm,pointer:row.report_pointer,scope});
  }
  return results;
}

function latest(c,type,field,value) {
  // field and type are selected by the caller, never by report contents.
  const row=c.store.db.prepare("SELECT payload FROM events WHERE type=? AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,?)=? ORDER BY seq DESC LIMIT 1")
    .get(type,c.factoryId,'$.'+field,value);
  return row && JSON.parse(row.payload);
}

export function retainSingleArm(c,lineage,cell) {
  const key=digest([c.factoryId,lineage.source_id,lineage.run_id,lineage.request_id,lineage.report_sha256,cell.pointer]);
  if (exists(c,'signal-cell/'+key)) return;
  const scope=cell.scope?digest([lineage.source_id,cell.scope]):null;
  const ref=put(c,'rsi_single_arm_measurement',{...lineage,...cell});
  event(c,'single_arm_cell','signal-cell/'+key,{scope,role:cell.role,ref});
  if (cell.role==='baseline') return;
  // Multiple deliveries of the same symptom while awaiting Lab share the open case.
  if (scope) {
    const prior=latest(c,'signal_diagnosis_requested','scope',scope);
    if (prior && !exists(c,'signal-complete/'+prior.case_id)) return;
  }
  const case_id=digest([c.factoryId,lineage.run_id,key]);
  const symptom=cell.goal===null?'Missing baseline for '+cell.metric:'Contract target missed for '+cell.metric;
  event(c,'signal_diagnosis_requested','signal-open/'+case_id,{key,case_id,scope,trigger:'single_arm',symptom,
    source_ref:ref,quantity:cell.metric,measured:cell.value,goal:cell.goal,unit:cell.unit,
    run_id:lineage.run_id,request_id:lineage.request_id,report_sha256:lineage.report_sha256});
}

export function finishSignal(c,request,ref) {
  if (request.trigger==='baseline_received') {
    event(c,'signal_completed','signal-complete/'+request.case_id,{case_id:request.case_id,ref,message:'Diagnosis recorded with Lab baseline'});
    return;
  }
  const cell=c.store.resolve(request.source_ref).payload.content;
  const advisory='Please provide a measured reference-arm baseline for '+cell.metric+' ('+cell.unit+') on the same model, hardware, protocol and workload. '+
    'Test '+cell.test_id+', workload '+(cell.workload??'as declared')+', profile '+(cell.profile??'as declared')+
    '. Observed '+cell.value+(cell.goal===null?'':', contract target '+cell.goal)+'. Case '+request.case_id+'.';
  event(c,'signal_baseline_requested','signal-wait/'+request.case_id,{case_id:request.case_id,request_id:request.request_id,
    run_id:request.run_id,report_sha256:request.report_sha256,scope:request.scope,source_ref:request.source_ref,finding_ref:ref,advisory});
}

export function pendingBaselinePosts(c) {
  return c.store.db.prepare(`SELECT payload FROM events e WHERE type='signal_baseline_requested'
    AND json_extract(payload,'$.factory_id')=? AND NOT EXISTS
    (SELECT 1 FROM events d WHERE d.id='signal-posted/'||json_extract(e.payload,'$.case_id')) ORDER BY seq`)
    .all(c.factoryId).map(row=>JSON.parse(row.payload));
}
export function confirmBaselinePost(c,wait,receipt) {
  const id='signal-posted/'+wait.case_id;
  c.store.transaction(()=>{if (!exists(c,id)) event(c,'signal_baseline_posted',id,{case_id:wait.case_id,receipt});});
}

// Run inside the tick transaction. A matching, verified reference measurement can
// arrive before the mailbox acknowledgement, after restart, or before the first tick.
export function resumeBaselines(c) {
  const rows=c.store.db.prepare(`SELECT e.payload FROM events e WHERE type='signal_baseline_requested'
    AND json_extract(payload,'$.factory_id')=? AND EXISTS(SELECT 1 FROM events p WHERE p.id='signal-posted/'||json_extract(e.payload,'$.case_id'))
    AND NOT EXISTS(SELECT 1 FROM events r WHERE r.id='signal-resume/'||json_extract(e.payload,'$.case_id'))`).all(c.factoryId);
  for (const row of rows) {
    const wait=JSON.parse(row.payload);
    if (!wait.scope) continue;
    const result=c.store.db.prepare(`SELECT payload FROM events WHERE type='single_arm_cell'
      AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.role')='baseline'
      AND json_extract(payload,'$.scope')=? AND seq>(SELECT seq FROM events WHERE id=?) ORDER BY seq DESC LIMIT 1`)
      .get(c.factoryId,wait.scope,'signal-open/'+wait.case_id);
    if (!result) continue;
    const baselineRef=JSON.parse(result.payload).ref;
    const baseline=c.store.resolve(baselineRef).payload.content,original=c.store.resolve(wait.source_ref).payload.content;
    if (baseline.report_sha256===original.report_sha256 || baseline.request_id===original.request_id) continue;
    const key=digest([wait.case_id,baselineRef]);
    const source_ref=put(c,'rsi_baseline_response',{original,baseline,previous_finding:c.store.resolve(wait.finding_ref).payload.content.summary,
      evidence_refs:[wait.source_ref,wait.finding_ref,baselineRef]},[wait.source_ref,wait.finding_ref,baselineRef]);
    event(c,'signal_diagnosis_requested','signal-resume/'+wait.case_id,{case_id:wait.case_id,key,scope:wait.scope,source_ref,
      trigger:'baseline_received',symptom:'Lab baseline received for '+original.metric,quantity:original.metric,
      measured:original.value,baseline:baseline.value,unit:original.unit,run_id:wait.run_id,request_id:wait.request_id});
  }
}
