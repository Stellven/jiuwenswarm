import {connect} from 'node:net';
import {execFile} from 'node:child_process';
import path from 'node:path';
import {readFileSync} from 'node:fs';
import {fileURLToPath,pathToFileURL} from 'node:url';
import {digest} from '../rsi/records/index.js';
import {attachSubmission,forFinding,validateCriterion} from './repair-cases.mjs';
import {currentCCResolution,invalidateCCLookup} from './cc-lookup-qa.mjs';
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
    if (route.case_id!==undefined && (route.read_only!==true || route.direct || !sha(route.case_id)))
      throw Error('Case-scoped Factory QA requires a read-only route and exact case identity');
    if (route.direct && !(Object.keys(route.direct).length===3 && id(route.direct.cc) &&
        sha(route.direct.parent_release) && id(route.direct.check_profile)))
      throw Error('A direct CC route must pin the capsule, parent and qualification profile');
    if (route.patch_evidence && (!route.direct || typeof route.patch_evidence.path!=='string' ||
        !path.isAbsolute(route.patch_evidence.path) || !sha(route.patch_evidence.sha256)))
      throw Error('Markdown patch evidence requires an absolute file path and SHA-256');
    if (route.success !== undefined) validateCriterion(route.success);
    runs.add(route.run_id);
  }
  return routes;
}

export function matchesFactoryInventoryRoute(route,request) {
  if (route.case_id!==undefined) return route.read_only===true && route.case_id===request.case_id;
  return route.run_id===request.run_id || route.run_id===request.native_factory_run_id;
}

export function ccPrompt(route) {
  if (!route) return {};
  return {cc_request_skill:ccRequestSkill,cc_request_output:{
    instruction:'When evidence justifies a CC change, return cc_request with mode, why and capability (new only). Supply the CC ID only if established. For a missing identity set cc to null and describe the intended target in target_hint. Include the exact operation name in operation when known. A separate QA agent will check Factory evidence. A direct fix requires the original exact UTF-8 unified diff in patch. Leave out the request if there is no justified change.',
    modes:route.direct?['new','indirect','direct']:['new','indirect'],
    ...(route.direct && {direct:route.direct})}};
}

export function ccAction(output,route,patchRef) {
  if (!route || !output || typeof output!=='object') return null;
  const allowed=['mode','cc','why','target_hint','operation',...(output.mode==='new'?['capability']:[]),...(output.mode==='direct'?['patch']:[])];
  if (Object.keys(output).some(key=>!allowed.includes(key)) || !['new','indirect','direct'].includes(output.mode) ||
      !nonempty(output.why) || output.mode==='new' && !nonempty(output.capability) ||
      output.target_hint!==undefined && !nonempty(output.target_hint) ||
      output.operation!==undefined && !nonempty(output.operation)) return null;
  const known=id(output.cc) && output.cc.length<=160 && !['unknown','unspecified','unidentified','none','tbd','null'].includes(output.cc);
  if (output.cc!=null && typeof output.cc!=='string') return null;
  if (output.mode==='direct' && (!route.direct || (known && output.cc!==route.direct.cc) ||
      (patchRef ? Object.hasOwn(output,'patch') :
        typeof output.patch!=='string' || !output.patch.length || Buffer.byteLength(output.patch)>maxPatch))) return null;
  return {mode:output.mode,cc:known?output.cc:null,why:output.why,...(output.mode==='new'&&{capability:output.capability}),
    ...(!known && nonempty(output.target_hint??output.cc) && {target_hint:output.target_hint??output.cc}),
    ...(!known && output.operation && (id(output.operation) && output.operation.length<=160
      ? {operation:output.operation} : {operation_hint:output.operation})),
    ...(output.mode==='direct'&&(patchRef?{patch_ref:patchRef}:{patch:output.patch})),route_pin:digest(route)};
}

const endpoint=()=>process.env.RSI_CC_SOCKET || path.join(process.env.XDG_RUNTIME_DIR??'/run/user/'+process.getuid(),'rsi-cc-submit','submit.sock');

function exchange(packet) {
  return new Promise((resolve,reject)=>{
    const socket=connect(endpoint());
    const chunks=[];
    let size=0;
    socket.setTimeout(32000,()=>socket.destroy(Error('CC submission socket timed out')));
    socket.once('error',reject);
    socket.once('connect',()=>socket.end(JSON.stringify(packet)));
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

const hostDelivery=(run_id,proposal,route_pin)=>exchange({run_id,proposal,route_pin});
export const lookupCCs=(run_id,query={})=>exchange({run_id,lookup:query});

export const lookupRepair=(route,proposal)=>exchange({run_id:route.run_id,route_pin:digest(route),repair_proposal:proposal});

export function readRepairReceipts(route,proposal) {
  return new Promise((resolve,reject)=>{
    const reader=fileURLToPath(new URL('./repair_receipts.py',import.meta.url));
    const child=execFile(route.python??'python3',['-B',reader],{timeout:10000,maxBuffer:65536,windowsHide:true},
      (error,stdout)=>{if (error) return reject(Error('Factory repair receipts unavailable'));
        try {resolve(JSON.parse(stdout));} catch(error) {reject(error);}});
    child.stdin.on('error',error=>{if (error.code!=='EPIPE') reject(error);});
    child.stdin.end(JSON.stringify({route,proposal}));
  });
}

function readCatalog(route,query) {
  return new Promise((resolve,reject)=>{
    const child=execFile(route.python??'python3',['-B','-m','jiuwenswarm.factory.rsi_cc_lookup',
      route.home,route.task_id,route.node_id,route.finding_id],{cwd:route.factoryPath,timeout:30000,
        maxBuffer:65536,windowsHide:true},(error,stdout)=>{
      if (error) return reject(Error('Factory capsule lookup unavailable on this route'));
      try {resolve(JSON.parse(stdout));} catch {reject(Error('Invalid Factory capsule lookup response'));}
    });
    child.stdin.on('error',error=>{if(error.code!=='EPIPE')reject(Error('Factory capsule lookup unavailable'));});
    child.stdin.end(JSON.stringify(query));
  });
}

// Each completed diagnosis and its exact destination are durable before contacting the host.
export async function sendDiagnosisProposal(c,routes,deliver=hostDelivery,authorized=()=>true,onlyRef) {
  if (!routes.length) return;
  const pending=c.store.db.prepare(`SELECT payload FROM events e WHERE type='rsi_cc_diagnosis_ready'
    AND json_extract(payload,'$.factory_id')=?
    AND NOT EXISTS (SELECT 1 FROM events WHERE id='cc-diagnosis-sent/'||json_extract(e.payload,'$.ref.sha256')) ORDER BY seq`);
  for (const row of pending.all(c.factoryId)) {
    if (!authorized()) return;
    const {factory_id,ref,run_id,resolution_ref}=JSON.parse(row.payload);
    if (onlyRef && (ref.id!==onlyRef.id || ref.sha256!==onlyRef.sha256)) continue;
    if (forFinding(c,ref)?.next==='stopped') continue;
    const done='cc-diagnosis-sent/'+ref.sha256;
    const route=routes.find(item=>item.run_id===run_id);
    const record=c.store.resolve(ref);
    const action=record.payload.content.cc_request;
    if (!route || !action || action.route_pin!==digest(route)) continue;
    if (resolution_ref && !currentCCResolution(c,ref,resolution_ref)) continue;
    const lastTry=c.store.db.prepare("SELECT payload FROM events WHERE type='rsi_cc_delivery_retry' AND json_extract(payload,'$.ref.sha256')=? ORDER BY seq DESC LIMIT 1").get(ref.sha256);
    const retry=lastTry?JSON.parse(lastTry.payload):null;
    if (retry?.next_at>c.now()) continue;
    let result;
    try {
      const request={mode:action.mode,cc:action.cc,why:action.why};
      if (action.capability!==undefined) request.capability=action.capability;
      if (request.mode==='indirect' && action.parent_release) request.parent_release=action.parent_release;
      if (request.mode==='direct') Object.assign(request,route.direct);
      if (resolution_ref) {
        const proof=c.store.resolve(resolution_ref).payload.content;
        request.cc=proof.cc;
        request.resolution_ref=resolution_ref;
        if (proof.parent_release) request.parent_release=proof.parent_release;
      }
      let patch=action.patch===undefined?undefined:Buffer.from(action.patch,'utf8');
      if (action.mode==='direct' && record.payload.content.markdown_ref) {
        const markdown=c.store.resolve(record.payload.content.markdown_ref);
        const original=markdown.payload.content.patch_ref;
        if (!original || !action.patch_ref || digest(original)!==digest(action.patch_ref) ||
            !markdown.refs.some(link=>digest(link)===digest(original))) throw Error('No original Markdown patch evidence');
        const artifact=c.store.resolve(original);
        const content=artifact.payload.content;
        patch=Buffer.from(content.base64,'base64');
        if (artifact.factory_id!==c.factoryId || artifact.payload.artifact_type!=='rsi_cc_original_diff' ||
            content.sha256!==route.patch_evidence?.sha256 || digest(patch)!==content.sha256)
          throw Error('Original patch bytes differ from their evidence pin');
      }
      result=await submitCCRequest(c,route,{...request,finding_ref:ref,finding_id:route.finding_id},patch,
        (_target,packet)=>deliver(run_id,packet,action.route_pin));
    } catch(error) {
      if (resolution_ref && error.message.includes('Stale CC lookup evidence')) {
        invalidateCCLookup(c,ref,'Capsule evidence changed before handoff. Queued a fresh QA lookup.');
        continue;
      }
      const attempts=Math.min(8,(retry?.attempts??0)+1);
      const message='Capsule proposal awaits Factory handoff: '+error.message.slice(0,160);
      const at=c.now();
      const data={factory_id,run_id,ref,attempts,message,at:new Date(at).toISOString(),next_at:at+Math.min(300000,6000*2**(attempts-1))};
      c.store.appendEvent('rsi_cc_delivery_retry',data);
      if (retry?.message!==message) c.store.appendEvent('orchestration_cc_delivery',data);
      continue;
    }
    c.store.transaction(()=>{
      attachSubmission(c,route,ref,result,resolution_ref);
      if (!c.store.db.prepare('SELECT 1 FROM events WHERE id=?').get(done))
        c.store.appendEvent('rsi_cc_diagnosis_submitted',{factory_id,run_id,ref,proposal_id:result.proposal_id},{id:done});
    });
    return result;
  }
}

export async function acceptPacket(routes,request,submit=factorySubmit,lookup=readCatalog) {
  const route=routes.find(item=>item.run_id===request?.run_id);
  if (route && Object.hasOwn(request,'lookup')) {
    const query=request.lookup;
    if (Object.keys(request).some(key=>!['run_id','lookup'].includes(key)) ||
        !query || Array.isArray(query) || typeof query!=='object' ||
        Object.keys(query).some(key=>!['cc','operation','offset'].includes(key)) ||
        ['cc','operation'].some(key=>Object.hasOwn(query,key) && (!id(query[key]) || query[key].length>160)) ||
        Object.hasOwn(query,'offset') && (!Number.isSafeInteger(query.offset) || query.offset<0 || query.offset>100000))
      throw Error('Invalid route-scoped Factory capsule lookup');
    const snapshot=await lookup(route,query);
    if (snapshot.task_id!==route.task_id || snapshot.node_id!==route.node_id || snapshot.finding_id!==route.finding_id ||
        digest(snapshot.query)!==digest(query)) throw Error('Factory capsule lookup destination differs');
    const result={...snapshot,run_id:route.run_id,route_pin:digest(route)};
    return {...result,inventory_sha256:digest(result)};
  }
  if (route?.read_only) throw Error('Factory QA route supports read-only inventory lookup');
  if (request?.repair_proposal !== undefined) {
    if (!route || request.route_pin!==digest(route) || !nonempty(request.repair_proposal) ||
        Object.keys(request).some(key=>!['run_id','route_pin','repair_proposal'].includes(key)))
      throw Error('Repair receipt read outside the enrolled route');
    const rows=await readRepairReceipts(route,request.repair_proposal);
    return {route_pin:request.route_pin,proposal_id:request.repair_proposal,rows};
  }
  const p=request?.proposal;
  if (!route || request.route_pin!==digest(route) || !p || Object.hasOwn(p,'route_pin') || !p.rsi_finding_ref || p.finding_id!==route.finding_id ||
      !['new','indirect','direct'].includes(p.mode)) throw Error('CC submission is outside the enrolled run');
  if (p.mode==='direct' && (!route.direct || Object.keys(route.direct).some(k=>p[k]!==route.direct[k])))
    throw Error('Direct repair differs from the enrolled capsule or profile');
  const receipt=await submit(route,{...p,route_pin:request.route_pin});
  if (receipt?.route_pin!==request.route_pin) throw Error('Factory receipt differs from enrolled route');
  return receipt;
}

async function main() {
  let size=0; const pieces=[];
  for await (const chunk of process.stdin) {
    size+=chunk.length;
    if(size>maxPacket) throw Error('CC submission packet exceeds bounds');
    pieces.push(chunk);
  }
  // A connect-only readiness probe is not an invalid submission.
  if (!size) return;
  const routes=routesFromFile(process.env.RSI_CC_ROUTES);
  if (!routes.length) throw Error('No CC routes enrolled. Check RSI_CC_ROUTES for the submission service.');
  const result=await acceptPacket(routes,JSON.parse(Buffer.concat(pieces).toString('utf8')));
  process.stdout.write(JSON.stringify(result));
}
if(process.argv[1] && import.meta.url===pathToFileURL(path.resolve(process.argv[1])).href) {
  await main().catch(e=>{
    const error=e.message.slice(0,900);
    process.stderr.write('RSI CC submission failed: '+(error.startsWith('No CC routes')?error:'invalid packet, route or Factory receipt')+'\n');
    process.stdout.write(JSON.stringify({error}));
    process.exitCode=1;
  });
}
