import {execFile} from 'node:child_process';
import {fileURLToPath} from 'node:url';
import {digest} from '../rsi/records/index.js';
import {artifact} from '../integrations/m2/assess.js';

const file='jiuwenswarm/factory/scheduler.py';
const sha=v=>typeof v==='string' && /^[a-f0-9]{64}$/.test(v);

// Only an authenticated host boundary can contradict the Scheduler. A model's
// free-form finding is never interpreted as a file, a command or a patch.
export function finalizationReplay(packet) {
  if (packet.gap || !Array.isArray(packet.run)) return null;
  const rows=packet.run;
  const graph=rows.find(r=>r.kind==='accepted_graph');
  if (!graph) return null;
  const boundary=rows.findLast(r=>r.kind==='scheduler_component_boundary');
  if (!boundary) return null;
  const call=rows.find(r=>r.kind==='capsule_call_output' && r.call_id===boundary.call_id &&
    r.node_id===boundary.node_id);
  const nodes=boundary.graph?.nodes;
  const {waiting,to_finalize:observed}=boundary.next_work??{};
  if (!call || !Array.isArray(nodes) || !Array.isArray(observed) || !waiting ||
      !Number.isSafeInteger(boundary.graph.rev) || !Array.isArray(graph.nodes)) return null;
  const accepted=new Set(graph.nodes.map(n=>n.node_id));
  const states=new Map(nodes.map(n=>[n.node_id,n.state]));
  if (states.size!==nodes.length || nodes.some(n=>!accepted.has(n.node_id)) ||
      observed.some(id=>!states.has(id))) return null;
  const eligible=nodes.filter(n=>!n.hold && ['ready','proposed'].includes(n.state) &&
    Array.isArray(n.depends_on) && n.depends_on.every(id=>states.get(id)==='done') &&
    waiting[n.node_id]==='waiting for the scheduler to finalize its node contract');
  const expected=eligible.map(n=>n.node_id);
  const missing=expected.filter(id=>!observed.includes(id));
  if (!missing.length || observed.some(id=>!expected.includes(id))) return null;
  return {boundary:boundary.id,call:call.id,graph:graph.id,graph_rev:boundary.graph.rev,
    expected,observed,missing};
}

export function schedulerChange(packet,binding,diagnosis) {
  if (diagnosis.owner!=='scheduler' || !binding || binding.run_id!==packet.run_id ||
      !binding.revision || !sha(binding.files?.[file])) return null;
  const replay=finalizationReplay(packet);
  if (!replay || !diagnosis.citations.includes(replay.boundary)) return null;
  return {schema:'rsi.scheduler-change/1',run_id:packet.run_id,revision:binding.revision,
    source_sha256:binding.files[file],target:'scheduler.next_work',replay,
    finding:diagnosis.finding,expected_behavior:'Return each eligible node ID exactly once in graph order.',
    checks:['reproduce missing IDs','preserve exact multiples','preserve larger frontiers','respect holds and dependencies']};
}

function trial(python,request) {
  return new Promise((resolve,reject)=>{
    const proc=execFile(python,['-B','-m','jiuwenswarm.factory.scheduler_change'],{
      cwd:fileURLToPath(new URL('../../../',import.meta.url)),timeout:90000,windowsHide:true,maxBuffer:262144
    },(error,stdout,stderr)=>{
      if(error) return reject(Error(stderr.slice(-450)||error.message));
      try {resolve(JSON.parse(stdout));} catch {reject(Error('Missing Scheduler trial receipt'));}
    });
    proc.stdin.on('error',reject);
    proc.stdin.end(JSON.stringify(request));
  });
}

export async function routeSchedulerChange(c,settings,packet,binding,diagnosis,finding) {
  const request=schedulerChange(packet,binding,diagnosis);
  if (!request) return null;
  const key=digest([c.factoryId,request.run_id,request.source_sha256,request.replay]);
  const get=id=>c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  const record=(stage,kind,body,refs)=>c.store.transaction(()=>{
    const id='scheduler-change/'+key+'/'+stage;
    const previous=get(id);
    if(previous) return JSON.parse(previous.payload).ref;
    const ref=artifact(c,kind,body,refs);
    c.store.appendEvent(kind,{factory_id:c.factoryId,run_id:request.run_id,key,ref,finding},{id});
    return ref;
  });
  const ref=record('request','scheduler_change_requested',request,[finding]);
  if (settings.scheduler_trial!==true) return {ref,status:'requested'};
  const prior=get('scheduler-change/'+key+'/result');
  if(prior) {
    const result=JSON.parse(prior.payload).ref;
    return {ref,result,status:c.store.resolve(result).payload.content.status};
  }
  const pending=c.store.resolve(ref).payload.content;
  const result=await trial(settings.python,pending);
  if (result.source_sha256!==pending.source_sha256 || result.run_id!==pending.run_id ||
      !['verified','rejected','unsupported'].includes(result.status)) throw Error('Unbound Scheduler trial');
  return {ref,result:record('result','scheduler_change_evaluated',result,[ref]),status:result.status};
}
