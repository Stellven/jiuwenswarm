import {execFile} from 'node:child_process';
import {readFileSync} from 'node:fs';
import {open} from 'node:fs/promises';
import path from 'node:path';
import {createRecord, digest, validateReference} from '../../rsi/records/index.js';

const hash = /^[0-9a-f]{64}$/;
const ccId = /^[a-z][a-z0-9._-]*$/;
const maxPatch = 1024 * 1024;
export const ccRequestSkill=readFileSync(new URL('../../rsi/skills/request-cc.v2.md',import.meta.url),'utf8');
const nonempty = value => typeof value === 'string' && value.trim() && value.length <= 4000;

function proposalPacket(c, proposal, patch) {
  const {mode,cc,why,capability,parent_release,check_profile,finding_id,finding_ref} = proposal;
  const permitted = ['mode','cc','why','capability','finding_id','finding_ref','resolution_ref',
    ...(mode!=='new' ? ['parent_release'] : []), ...(mode==='direct' ? ['check_profile'] : [])];
  if (Object.keys(proposal).some(k=>!permitted.includes(k)) ||
      !['new','indirect','direct'].includes(mode) || typeof cc!=='string' || !ccId.test(cc) ||
      !nonempty(why) || !nonempty(finding_id) || (mode==='new' && !nonempty(capability)) ||
      (capability!==undefined && !nonempty(capability)) ||
      (parent_release!==undefined && (typeof parent_release!=='string' || !hash.test(parent_release)))) {
    throw Error('Invalid CC proposal mode, target, evidence or release');
  }
  validateReference(finding_ref);
  const source = c.store.resolve(finding_ref);
  if (source.factory_id!==c.factoryId || source.visibility!=='development' ||
      !(source.kind==='finding' && source.payload.status==='current' ||
        source.kind==='artifact' && source.payload.artifact_type==='rsi_diagnosis_advisory' && source.producer.role==='orchestrator')) {
    throw Error('A current development finding or RSI diagnosis for this Factory is required');
  }
  const packet = {mode,cc,why,finding_id,rsi_finding_ref:{id:finding_ref.id,sha256:finding_ref.sha256}};
  if (proposal.resolution_ref) {
    const record=c.store.resolve(proposal.resolution_ref);
    const proof=record.payload?.content;
    if (record.factory_id!==c.factoryId || record.visibility!=='development' || record.kind!=='artifact' ||
        record.payload.artifact_type!=='rsi_cc_lookup_resolution' || record.producer.role!=='orchestrator' ||
        proof?.status!=='resolved' || proof.cc!==cc || proof.mode!==mode || proof.finding_sha256!==finding_ref.sha256 ||
        proof.parent_release!==(parent_release??null) || !record.refs.some(ref=>ref.id===finding_ref.id && ref.sha256===finding_ref.sha256))
      throw Error('CC lookup resolution differs from this proposal');
    packet.rsi_resolution_ref=proposal.resolution_ref;
    if (mode==='new' && proof.operation) packet.rsi_resolution_operation=proof.operation;
  }
  if (capability!==undefined) packet.capability=capability;
  if (parent_release!==undefined) packet.parent_release=parent_release;
  if (mode==='direct') {
    if (!parent_release || typeof check_profile!=='string' || !ccId.test(check_profile) ||
        !Buffer.isBuffer(patch) || !patch.length || patch.length>maxPatch) {
      throw Error('A direct repair requires its parent digest, Factory check profile and 1 to 1048576 patch bytes');
    }
    Object.assign(packet,{patch_base64:patch.toString('base64'),patch_sha256:digest(patch),check_profile});
  } else if (patch!==undefined) throw Error('Only a direct repair accepts patch bytes');
  return packet;
}

export async function readPatch(file) {
  const handle=await open(file,'r');
  try {
    const stat=await handle.stat();
    if (!stat.isFile() || !stat.size || stat.size>maxPatch) throw Error('Expected a regular patch of 1 to 1048576 bytes');
    const buffer=Buffer.alloc(stat.size+1);
    let at=0;
    while (at<buffer.length) {
      const {bytesRead}=await handle.read(buffer,at,buffer.length-at);
      if (!bytesRead) break;
      at+=bytesRead;
    }
    if (at!==stat.size) throw Error('Patch changed while reading');
    return buffer.subarray(0,at);
  } finally {await handle.close();}
}

export function factorySubmit({home,task_id,node_id,factoryPath,python},packet) {
  return new Promise((resolve,reject)=>{
    const child=execFile(python??'python3',['-B','-m','jiuwenswarm.factory.rsi_cc_requests',home,task_id,node_id],{
      cwd:factoryPath,timeout:30000,maxBuffer:65536,windowsHide:true
    },(error,stdout,stderr)=>{
      if (error) return reject(Error('Factory rejected the CC proposal: '+(stderr.trim().split('\n').at(-1)||error.code)));
      try {resolve(JSON.parse(stdout));} catch {reject(Error('Factory returned an invalid CC proposal receipt'));}
    });
    child.stdin.on('error',error=>{if(error.code!=='EPIPE')reject(error);});
    child.stdin.end(JSON.stringify(packet));
  });
}

export async function submitCCRequest(c, target, proposal, patch, deliver=factorySubmit) {
  if (!nonempty(target.task_id) || !nonempty(target.node_id) || !path.isAbsolute(target.home))
    throw Error('Factory home, task and node are required');
  const packet=proposalPacket(c,proposal,patch);
  const routePin=target.run_id ? digest(target) : undefined;
  const key=digest([c.factoryId,target.home,target.task_id,target.node_id,packet,...(routePin?[routePin]:[])]);
  const event=(id)=>c.store.db.prepare('SELECT payload FROM events WHERE id=?').get(id);
  const intentId='rsi-cc-proposal/'+key, ackId='rsi-cc-submitted/'+key;
  const intent=c.store.transaction(()=>{
    const prior=event(intentId);
    if (prior) return JSON.parse(prior.payload);
    const ref=c.store.put(createRecord({factory_id:c.factoryId,kind:'artifact',refs:[proposal.finding_ref,...(proposal.resolution_ref?[proposal.resolution_ref]:[])],
      producer:{role:'proposer',skills:[digest(ccRequestSkill)],models:[]},
      payload:{artifact_type:'rsi_cc_proposal',content:{task_id:target.task_id,node_id:target.node_id,proposal:packet}}}));
    const record={factory_id:c.factoryId,key,ref};
    c.store.appendEvent('rsi_cc_proposed',record,{id:intentId});
    return record;
  });
  const submitted=event(ackId);
  if (submitted) return JSON.parse(submitted.payload);
  const receipt=await deliver(target,packet);
  if (!receipt || !nonempty(receipt.proposal_id) || receipt.task_id!==target.task_id ||
      receipt.node_id!==target.node_id || receipt.mode!==packet.mode || routePin!==receipt.route_pin)
    throw Error('CC proposal receipt differs from its request');
  const result={...intent,proposal_id:receipt.proposal_id,task_id:target.task_id,node_id:target.node_id,mode:packet.mode,
    ...(routePin && {route_pin:routePin})};
  return c.store.transaction(()=>{
    const prior=event(ackId);
    if (prior) {
      const saved=JSON.parse(prior.payload);
      if (saved.proposal_id!==result.proposal_id) throw Error('Conflicting Factory receipts for one CC proposal');
      return saved;
    }
    c.store.appendEvent('rsi_cc_submitted',result,{id:ackId});
    return result;
  });
}
