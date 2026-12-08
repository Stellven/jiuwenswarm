import {connect} from 'node:net';
import path from 'node:path';
import {readFileSync} from 'node:fs';
import {pathToFileURL} from 'node:url';
import {digest} from '../rsi/records/index.js';
import {ccRequestSkill,factorySubmit,submitCCRequest} from '../integrations/m2/cc-request.js';

const maxPacket=1500000;
const maxPatch=1024*1024;
const nonempty=value=>typeof value==='string' && value.length>0 && value.length<=4000;
const id=value=>typeof value==='string' && /^[a-z][a-z0-9._-]*$/.test(value);
const sha=value=>typeof value==='string' && /^[0-9a-f]{64}$/.test(value);

export function routesFromFile(file) {
  if (!file) return [];
  const {routes}=JSON.parse(readFileSync(file,'utf8'));
  if (!Array.isArray(routes) || routes.length>256) throw Error('Expected an array of enrolled CC routes');
  const runs=new Set();
  for (const route of routes) {
    if (!route || !path.isAbsolute(route.home) || !path.isAbsolute(route.factoryPath) ||
        ![route.run_id,route.task_id,route.node_id,route.finding_id].every(nonempty) || runs.has(route.run_id))
      throw Error('Each CC route must enroll one distinct run, destination and Factory finding');
    if (route.direct && !(Object.keys(route.direct).length===3 && id(route.direct.cc) &&
        sha(route.direct.parent_release) && id(route.direct.check_profile)))
      throw Error('A direct CC route must pin the capsule, parent and qualification profile');
    runs.add(route.run_id);
  }
  return routes;
}

export function ccPrompt(route) {
  if (!route) return {};
  return {cc_request_skill:ccRequestSkill,cc_request_output:{
    instruction:'When the finding justifies a CC change, add optional cc_request with mode, cc, why and capability (new only). For a direct fix include the exact UTF-8 unified diff in patch. Omit cc_request when evidence is insufficient. This only submits a proposal to Scheduler.',
    modes:route.direct?['new','indirect','direct']:['new','indirect'],
    ...(route.direct && {direct:route.direct})}};
}

export function ccAction(output,route) {
  if (!route || !output || typeof output!=='object') return null;
  const allowed=['mode','cc','why',...(output.mode==='new'?['capability']:[]),...(output.mode==='direct'?['patch']:[])];
  if (Object.keys(output).some(key=>!allowed.includes(key)) || !['new','indirect','direct'].includes(output.mode) ||
      !id(output.cc) || !nonempty(output.why) || output.mode==='new' && !nonempty(output.capability)) return null;
  if (output.mode==='direct' && (!route.direct || output.cc!==route.direct.cc ||
      typeof output.patch!=='string' || !output.patch.length || Buffer.byteLength(output.patch)>maxPatch)) return null;
  return {mode:output.mode,cc:output.cc,why:output.why,...(output.mode==='new'&&{capability:output.capability}),
    ...(output.mode==='direct'&&{patch:output.patch}),route_pin:digest(route)};
}

const endpoint=()=>process.env.RSI_CC_SOCKET || path.join(process.env.XDG_RUNTIME_DIR??'/run/user/'+process.getuid(),'rsi-cc-submit','submit.sock');

function hostDelivery(runId,packet) {
  return new Promise((resolve,reject)=>{
    const socket=connect(endpoint());
    const chunks=[];
    let size=0;
    socket.setTimeout(32000,()=>socket.destroy(Error('CC submission socket timed out')));
    socket.once('error',reject);
    socket.once('connect',()=>socket.end(JSON.stringify({run_id:runId,proposal:packet})));
    socket.on('data',bytes=>{
      size+=bytes.length;
      if(size>65536) socket.destroy(Error('CC submission receipt exceeds bounds'));
      else chunks.push(bytes);
    });
    socket.once('end',()=>{
      try {
        const result=JSON.parse(Buffer.concat(chunks).toString('utf8'));
        if (result.error) throw Error(result.error);
        resolve(result);
      } catch(error) {reject(error);}
    });
  });
}

// Each completed diagnosis and its exact destination are durable before contacting the host.
export async function sendDiagnosisProposal(c,routes,deliver=hostDelivery) {
  if (!routes.length) return;
  const pending=c.store.db.prepare(`SELECT payload FROM events e WHERE type='rsi_cc_diagnosis_ready'
    AND json_extract(payload,'$.factory_id')=?
    AND NOT EXISTS (SELECT 1 FROM events WHERE id='cc-diagnosis-sent/'||json_extract(e.payload,'$.ref.sha256')) ORDER BY seq`);
  for (const row of pending.all(c.factoryId)) {
    const {factory_id,ref,run_id}=JSON.parse(row.payload);
    const done='cc-diagnosis-sent/'+ref.sha256;
    const route=routes.find(item=>item.run_id===run_id);
    const record=c.store.resolve(ref);
    const action=record.payload.content.cc_request;
    if (!route || !action || action.route_pin!==digest(route)) continue;
    const request={mode:action.mode,cc:action.cc,why:action.why};
    if (action.capability!==undefined) request.capability=action.capability;
    if (request.mode==='direct') Object.assign(request,route.direct);
    const result=await submitCCRequest(c,route,{...request,finding_ref:ref,finding_id:route.finding_id},
      action.patch===undefined?undefined:Buffer.from(action.patch,'utf8'),(_target,packet)=>deliver(run_id,packet));
    c.store.transaction(()=>{
      if (!c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get(done))
        c.store.appendEvent('rsi_cc_diagnosis_submitted',{factory_id,run_id,ref,proposal_id:result.proposal_id},{id:done});
    });
    return result;
  }
}

export async function acceptPacket(routes,request,submit=factorySubmit) {
  const route=routes.find(item=>item.run_id===request?.run_id);
  const p=request?.proposal;
  if (!route || !p || !p.rsi_finding_ref || p.finding_id!==route.finding_id ||
      !['new','indirect','direct'].includes(p.mode)) throw Error('CC submission is outside the enrolled run');
  if (p.mode==='direct' && (!route.direct || Object.keys(route.direct).some(k=>p[k]!==route.direct[k])))
    throw Error('Direct repair differs from the enrolled capsule or profile');
  return submit(route,p);
}

async function main() {
  let size=0; const pieces=[];
  for await (const chunk of process.stdin) {
    size+=chunk.length;
    if(size>maxPacket) throw Error('CC submission packet exceeds bounds');
    pieces.push(chunk);
  }
  const routes=routesFromFile(process.env.RSI_CC_ROUTES);
  const result=await acceptPacket(routes,JSON.parse(Buffer.concat(pieces).toString('utf8')));
  process.stdout.write(JSON.stringify(result));
}
if(process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  await main().catch(e=>{process.stdout.write(JSON.stringify({error:e.message.slice(0,900)}));process.exitCode=1;});
}
