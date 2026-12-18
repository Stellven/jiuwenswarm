import {createRecord,digest} from '../rsi/records/index.js';

const eventType='orchestration_repair_case';
const hash=value=>typeof value==='string' && /^[a-f0-9]{64}$/.test(value);
const named=value=>typeof value==='string' && value.trim().length>0 && value.length<256;

export function validateCriterion(rule) {
  const valid=rule?.kind==='node' ? named(rule.operation) && hash(rule.inputs_sha256) &&
    Array.isArray(rule.output_path) && rule.output_path.length>0 && rule.output_path.length<=16 &&
    rule.output_path.every(named) && (['boolean','string'].includes(typeof rule.expected) ||
    Number.isFinite(rule.expected) && Math.abs(rule.expected)<=Number.MAX_SAFE_INTEGER) :
    rule?.kind==='lab' && [rule.metric,rule.unit,rule.test_id,rule.baseline_arm,rule.candidate_arm].every(named) &&
    rule.baseline_arm!==rule.candidate_arm && (rule.workload===null || named(rule.workload)) &&
    hash(rule.contract_sha256) && Number.isFinite(rule.minimum_gain) && rule.minimum_gain>=0;
  if (!valid) throw Error('Invalid enrolled repair success criterion');
}

function journal(c,field,value) {
  const sql="SELECT payload FROM events WHERE type=? AND json_extract(payload,'$.factory_id')=?"+
    (field?" AND json_extract(payload,'$."+field+"')=?":"")+" ORDER BY seq";
  return c.store.db.prepare(sql).all(eventType,c.factoryId,...(field?[value]:[])).map(row=>JSON.parse(row.payload));
}

export function repairCases(c) {
  return c.store.db.prepare(`SELECT payload, max(seq) FROM events WHERE type=?
    AND json_extract(payload,'$.factory_id')=? GROUP BY json_extract(payload,'$.case_id') ORDER BY max(seq)`)
    .all(eventType,c.factoryId).map(row=>JSON.parse(row.payload));
}
const latest=(c,id)=>journal(c,'case_id',id).at(-1);
export function forFinding(c,ref) {
  const state=journal(c,'finding_sha256',ref.sha256).at(-1);
  return state && latest(c,state.case_id);
}
function record(c,state,update,key) {
  const id='repair/'+digest([state.case_id,key]);
  if (c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get(id)) return latest(c,state.case_id);
  const next={...state,...update,at:new Date(c.now()).toISOString()};
  c.store.appendEvent(eventType,next,{id});
  return next;
}

export function stopRepair(c,{case_id,reason}) {
  if (!named(reason)) throw Error('Stopping a repair requires a reason');
  return c.store.transaction(()=>{
    const state=latest(c,case_id);
    if (!state) throw Error('Unknown repair case');
    if (['closed','stopped'].includes(state.next)) return state;
    return record(c,state,{next:'stopped',message:reason},'stop');
  });
}

export function openRepair(c,route,ref,request={}) {
  const content=c.store.resolve(ref).payload.content??{};
  const original=request.case_id && latest(c,request.case_id);
  const case_id=original?.case_id??(request.trigger==='engine_improvement'?request.case_id:null)??digest([c.factoryId,route.run_id,request.key??ref.sha256]);
  const existing=latest(c,case_id);
  if (existing && (!original || existing.next==='stopped')) return existing;
  if (route.success) validateCriterion(route.success);
  const action=content.cc_request;
  const state=original??{case_id,factory_id:c.factoryId,run_id:route.run_id,node_id:route.node_id,
    task_id:route.task_id,route_pin:digest(route),original_ref:ref,source_ref:request.source_ref??ref,
    original_measurement:request.quantity?{quantity:request.quantity,measured:request.measured??null,
      baseline:request.baseline??null,unit:request.unit??null}:null,
    criterion:route.success??null,claim:(request.question??action?.why??content.summary??'Investigate finding').slice(0,500)};
  return record(c,state,{finding_sha256:ref.sha256,finding_ref:ref,cc:action?.cc??route.direct?.cc??state.cc??null,
    hypothesis:(content.summary??action?.why??state.claim).slice(0,600),proposal_id:null,proposal_ref:null,
    evidence_ref:null,qualification:null,patch_sha256:null,version:null,release:null,
    next:action?(action.cc?'handoff':'qa'):content.format==='text/markdown'?'markdown':'evidence',
    message:'Diagnosis recorded'},['finding',ref]);
}

export function linkAction(c,route,original,ref) {
  const state=forFinding(c,original);
  return openRepair(c,route,ref,state?{case_id:state.case_id}:{});
}

// Recover already acknowledged handoffs when upgrading an existing controller journal.
// The original route pin and immutable proposal both have to match the enrollment.
export function recoverRepairs(c,routes) {
  if (!routes.length) return;
  const submissions=c.store.db.prepare(`SELECT payload FROM events e WHERE type='rsi_cc_submitted'
    AND json_extract(payload,'$.factory_id')=? AND json_extract(payload,'$.route_pin') IS NOT NULL
    AND NOT EXISTS (SELECT 1 FROM events s WHERE s.type=? AND
      json_extract(s.payload,'$.factory_id')=json_extract(e.payload,'$.factory_id') AND
      json_extract(s.payload,'$.proposal_id')=json_extract(e.payload,'$.proposal_id'))`).all(c.factoryId,eventType);
  for (const row of submissions) {
    const result=JSON.parse(row.payload),route=routes.find(r=>digest(r)===result.route_pin);
    if (!route || result.task_id!==route.task_id || result.node_id!==route.node_id) continue;
    const packet=c.store.resolve(result.ref).payload.content.proposal;
    if (packet.finding_id!==route.finding_id) continue;
    c.store.transaction(()=>attachSubmission(c,route,packet.rsi_finding_ref,result,packet.rsi_resolution_ref));
  }
  for (const state of repairCases(c).filter(item=>item.next==='markdown')) {
    const done=c.store.db.prepare('SELECT payload FROM events WHERE id=?').get('markdown-handoff/'+state.finding_sha256);
    if (done) {
      const receipt=JSON.parse(done.payload);
      c.store.transaction(()=>record(c,state,{next:'evidence',message:receipt.reason??receipt.status,
        action_ref:receipt.resultRef??null},['markdown',state.finding_sha256]));
    }
  }
}

export function lookupProgress(c,task,status,message,details) {
  const state=forFinding(c,task.ref);
  if (!state || !['qa','handoff'].includes(state.next)) return;
  return record(c,state,{next:status==='resolved'?'handoff':'qa',message,qa:status,
    lookup_ref:details.resolution_ref??null},['qa',task.ref,status,message,details.resolution_ref??null]);
}

export function attachSubmission(c,route,ref,result,resolution) {
  const state=forFinding(c,ref)??openRepair(c,route,ref);
  const packet=c.store.resolve(result.ref).payload.content.proposal;
  const stopped=state.next==='stopped';
  return record(c,state,{next:stopped?'stopped':'scheduler',cc:packet.cc,proposal_id:result.proposal_id,proposal_ref:result.ref,
    parent_release:packet.parent_release??null,patch_sha256:packet.patch_sha256??null,
    lookup_ref:resolution??null,message:stopped?state.message:'Awaiting Scheduler admission'},['submitted',result.proposal_id]);
}

export function repairHistory(c,cc,limit=4) {
  if (!cc) return [];
  const attempts=new Map();
  for (const item of journal(c,'cc',cc)) {
    if (!item.proposal_id) continue;
    attempts.delete(item.proposal_id);
    attempts.set(item.proposal_id,Object.fromEntries(['case_id','hypothesis','parent_release','patch_sha256',
      'proposal_id','proposal_ref','release','version','qualification','next','message','evidence_ref'].filter(k=>k in item).map(k=>[k,item[k]])));
  }
  return [...attempts.values()].slice(-limit);
}

function receive(c,state,row,next,message) {
  const ref=c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,refs:[state.finding_ref,state.proposal_ref],
    producer:{role:'orchestrator',skills:[],models:[]},payload:{artifact_type:'rsi_repair_evidence',
      content:{case_id:state.case_id,proposal_id:state.proposal_id,task_id:state.task_id,node_id:state.node_id,receipt:row}}}));
  return record(c,state,{next,message,evidence_ref:ref,...(row.kind==='scheduler_parent' && {parent_release:row.parent_release}),...(row.kind==='registered' &&
    {version:row.version,release:row.release,qualification:row.qualification})},[state.proposal_id,row.kind,row.ref]);
}

function labResult(c,state) {
  const rule=state.criterion;
  for (const {payload:item} of c.store.events({type:'factory_report_decision'})) {
    if (item.factory_id!==c.factoryId || item.run_id!==state.run_id || item.task_id!==state.task_id || !hash(item.release_digest)) continue;
    for (const ref of item.decision.comparison_refs??[]) {
      const rec=c.store.resolve(ref),body=rec.payload.content;
      if (rec.factory_id!==c.factoryId || rec.visibility!=='development' || rec.payload.artifact_type!=='m2_sealed_arm_comparison' ||
          body.contract_sha256!==rule.contract_sha256 || body.admitted_release_digest!==item.release_digest ||
          !state.parent_release ||
          body.report_sha256!==item.report_sha256 || body.run_id!==state.run_id) continue;
      const cells=body.comparisons.filter(x=>x.test_id===rule.test_id && x.request===rule.workload && x.metric===rule.metric &&
        x.unit===rule.unit && x.baseline.arm===rule.baseline_arm && x.candidate.arm===rule.candidate_arm);
      if (cells.length!==1) continue;
      const x=cells[0], base=x.baseline.capsule_execution, candidate=x.candidate.capsule_execution;
      if (![base,candidate].every(pin=>pin && pin.cc===state.cc && pin.node_id===state.node_id &&
          named(pin.operation) && named(pin.attempt_id) && pin.evaluation_id===pin.attempt_id+':evaluation' &&
          pin.worker_result?.artifact_id===pin.attempt_id+':result.json' && hash(pin.worker_result.sha256) && hash(pin.execution_sha256)) ||
          base.release!==state.parent_release || candidate.release!==state.release || base.operation!==candidate.operation ||
          base.execution_sha256===candidate.execution_sha256 || base.attempt_id===candidate.attempt_id) continue;
      const gain=(x.candidate.value-x.baseline.value)*(x.direction==='higher'?1:-1);
      return {kind:'lab',ref:ref.sha256,comparison_ref:ref,release:state.release,passed:x.effect==='improved' && gain>=rule.minimum_gain,
        reason:`${x.metric}: ${x.baseline.value} to ${x.candidate.value} ${x.unit} (required gain ${rule.minimum_gain})`};
    }
  }
}

export async function pollRepair(c,state,route,lookup) {
  if (!route || digest(route)!==state.route_pin) return;
  const packet=state.next==='lab' && state.parent_release?null:await lookup(route,state.proposal_id);
  // A replacement controller will replay outstanding reads from the journal.
  if (!c.store.db.isOpen) return;
  if (packet && (packet.route_pin!==state.route_pin || packet.proposal_id!==state.proposal_id || !Array.isArray(packet.rows)))
    throw Error('Repair receipt destination changed');
  c.store.transaction(()=>{
    let current=latest(c,state.case_id);
    if (current.proposal_id!==state.proposal_id) return;
    for (const row of packet?.rows??[]) {
      if (typeof row.ref!=='string' || !row.ref) continue;
      if (row.kind==='admitted' && current.next==='scheduler')
        current=receive(c,current,row,'factory','Scheduler admitted the proposal');
      if (row.kind==='scheduler_parent' && !current.parent_release && hash(row.parent_release) &&
          ['factory','node','lab'].includes(current.next))
        current=receive(c,current,row,current.next,current.message);
      if (row.kind==='failed' && ['factory','node'].includes(current.next))
        current=receive(c,current,row,'diagnosis',row.reason);
      if (row.kind==='registered' && current.next==='factory' && row.cc===current.cc && hash(row.release))
        current=receive(c,current,row,current.criterion?.kind==='lab'?'lab':'node','Factory registered the child');
      if (row.kind==='node' && current.next==='node' && current.criterion?.kind==='node' &&
          row.node_id===current.node_id && row.release===current.release && row.operation===current.criterion.operation &&
          row.inputs_sha256===current.criterion.inputs_sha256 && row.expected===current.criterion.expected &&
          typeof row.passed==='boolean' && (!row.passed || row.actual===row.expected))
        current=receive(c,current,row,row.passed?'closed':'diagnosis',row.reason);
    }
    if (current.next==='lab') {
      const result=labResult(c,current);
      if (result) receive(c,current,result,result.passed?'closed':'diagnosis',result.reason);
    }
  });
}

const active=new WeakMap();
export function startRepairPoll(c,routes,lookup) {
  if (!routes.length) return;
  recoverRepairs(c,routes);
  if (!active.has(c)) active.set(c,new Map());
  const jobs=active.get(c);
  for (const state of repairCases(c)) {
    if (!['scheduler','factory','node','lab'].includes(state.next) || jobs.has(state.case_id)) continue;
    const route=routes.find(r=>r.run_id===state.run_id);
    if (!route) continue;
    jobs.set(state.case_id,pollRepair(c,state,route,lookup).catch(error=>{
      if (!c.store.db.isOpen) return;
      c.store.transaction(()=>{
        const current=latest(c,state.case_id);
        if (current.next===state.next) record(c,current,{message:error.message},['read-error',state.next,state.proposal_id,error.message]);
      });
    }).finally(()=>jobs.delete(state.case_id)));
  }
}

export function addRepairEvidence(c,{case_id,ref,reason}) {
  if (!named(reason)) throw Error('Describe what the new evidence changes');
  return c.store.transaction(()=>{
    const state=latest(c,case_id);
    if (!state) throw Error('Unknown repair case');
    const item=c.store.resolve(ref);
    if (item.factory_id!==c.factoryId || item.visibility!=='development') throw Error('Expected visible evidence for this Factory');
    if (c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get('repair/'+digest([case_id,['additional',ref]]))) return state;
    if (state.next!=='evidence') throw Error('This case is not waiting for additional diagnosis evidence');
    const evidence_ref=c.store.put(createRecord({kind:'artifact',factory_id:c.factoryId,refs:[ref,state.finding_ref],
      producer:{role:'orchestrator',skills:[],models:[]},payload:{artifact_type:'rsi_repair_evidence',
        content:{case_id,receipt:{kind:'additional',ref,reason},evidence_refs:[ref]}}}));
    return record(c,state,{next:'diagnosis',message:reason,evidence_ref},['additional',ref]);
  });
}

export function repairRequests(c) {
  return repairCases(c).filter(state=>state.next==='diagnosis').map(state=>({
    trigger:'repair',key:digest([state.case_id,state.evidence_ref]),case_id:state.case_id,run_id:state.run_id,
    source_ref:state.evidence_ref,question:state.claim,cc:state.cc,route_pin:state.route_pin,
    criterion:state.criterion,original_ref:state.original_ref,hypothesis:state.hypothesis,
    original_measurement:state.original_measurement
  }));
}
