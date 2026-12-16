import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdirSync,mkdtempSync,writeFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {main} from '../rsi/cli/index.js';
import {Store} from '../rsi/store/index.js';
import {createRecord,digest} from '../rsi/records/index.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {tick,control} from './orchestrator.mjs';
import {triage,guidance} from './observer_triage.mjs';
import {fileURLToPath} from 'node:url';
import {spawnSync} from 'node:child_process';
import {executedCapsule} from './component-action.mjs';
import {acceptPacket,ccAction} from './cc-handoff.mjs';

test('CLI submits all three request forms and recovers the exact diff after a lost acknowledgement',async t=>{
  const dir=mkdtempSync(path.join(tmpdir(),'cc-handoff-'));
  let store;
  t.after(()=>{store?.close();rmSync(dir,{recursive:true,force:true});});
  const home=path.join(dir,'factory'), workspace=path.join(dir,'rsi'), proposal=path.join(dir,'proposal.json');
  mkdirSync(home);
  await main(['init','--factory',home,'--workspace',workspace],{write(){}});
  store=new Store(workspace);
  const {factoryId}=store.events({type:'workspace_config'})[0].payload;
  const finding_ref=store.put(createRecord({kind:'finding',factory_id:factoryId,payload:{
    text:'Pinned source trace shows failure',knowledge_status:'measured',basis:'execution',status:'current',
    source:{path:'trace',line:1,sha256:digest('trace')},dependencies:[]}}));
  const context={cc:'sample',finding_id:'task-evidence',finding_ref,why:'Expected a valid result'};
  const patch=Buffer.from('--- a/tool.txt\r\n+++ b/tool.txt\r\n@@ -1 +1 @@\r\n-old\r\n+new\r\n');
  const patchPath=path.join(dir,'fix.diff');
  writeFileSync(patchPath,patch);
  const args=['cc-request','--workspace',workspace,'--home',home,'--task','test-task','--node','test-node','--proposal',proposal];
  let lost=true,calls=0,ack;
  const io={write:v=>{ack=v;},capabilities:{submitCCRequest:async(target,packet)=>{
    calls++;
    assert.deepEqual(packet.rsi_finding_ref,finding_ref);
    if (packet.mode==='direct') {
      assert.equal(packet.patch_sha256,digest(patch));
      assert.deepEqual(Buffer.from(packet.patch_base64,'base64'),patch);
      if(lost) {lost=false;throw Error('No acknowledgement');}
    }
    return {mode:packet.mode,task_id:target.task_id,node_id:target.node_id,proposal_id:'proposal-'+packet.mode};
  }}};
  for(const p of [{mode:'new',capability:'Export native result'},{mode:'indirect'},{mode:'direct',parent_release:'a'.repeat(64),check_profile:'repair'}]) {
    writeFileSync(proposal,JSON.stringify({...p,...context}));
    const cmd=p.mode==='direct'?[...args,'--patch',patchPath]:args;
    if (p.mode==='direct') await assert.rejects(main(cmd,io),/No acknowledgement/);
    await main(cmd,io);
    assert.equal(ack.proposal_id,'proposal-'+p.mode);
    await main(cmd,io);
  }
  assert.equal(calls,4);
  assert.equal(store.events({type:'rsi_cc_proposed'}).length,3);
  assert.equal(store.events({type:'rsi_cc_submitted'}).length,3);
  writeFileSync(proposal,JSON.stringify({...context,mode:'indirect',finding_ref:{...finding_ref,sha256:'0'.repeat(64)}}));
  await assert.rejects(main(args,io),/Reference not bound/);
  assert.equal(calls,4);
});

test('enrolled autonomous diagnosis hands off once on restart with host-bound evidence',async t=>{
  const {controller:c,open}=await fixture(t);
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:150000,days:7,expected:c.status().budget.id});
  const guide=await guidance(c,'3'),item=triage(c,guide,()=>null).candidates[0];
  triage(c,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  const route={run_id:item.run_id,home:path.resolve('factory'),factoryPath:path.resolve('.'),
    task_id:'task',node_id:'node',finding_id:'factory-finding'};
  let received;
  const settings={ccRoutes:[route],refresh:async()=>({stores:1}),model:async({input})=>{
    assert.match(JSON.parse(input).cc_request_skill,/Version: 2/);
    return {text:JSON.stringify({finding:'Confirmed fault',next_check:'Reproduce independently',
      cc_request:{mode:'indirect',cc:'sample',why:'Reject invalid outputs'}}),
      usage:{input_tokens:30,cached_input_tokens:0,output_tokens:10}};
  },ccDeliver:async(run_id,p,route_pin)=>acceptPacket([route],{run_id,proposal:p,route_pin},async (trusted,packet)=>{
    received=packet;
    return {mode:p.mode,task_id:trusted.task_id,node_id:trusted.node_id,proposal_id:'factory-receipt',route_pin:packet.route_pin};
  })};
  assert.equal((await tick(c,'3',settings)).state,'Diagnosis recorded.');
  const restarted=open();
  assert.equal((await tick(restarted,'3',settings)).proposal_id,'factory-receipt');
  assert.equal(received.finding_id,route.finding_id);
  assert.equal(restarted.store.resolve(received.rsi_finding_ref).payload.content.cc_request.mode,'indirect');
  assert.equal((await tick(restarted,'3',settings)).state,'Watching for diagnosis requests');
  assert.equal(restarted.store.events({type:'rsi_cc_submitted'}).length,1);
  assert.equal(restarted.store.events({type:'rsi_cc_submitted'})[0].payload.route_pin,digest(route));
  await assert.rejects(acceptPacket([{...route,home:route.home+'-other'}],
    {run_id:item.run_id,route_pin:digest(route),proposal:received},()=>assert.fail('stale route imported')),/outside/);
  await assert.rejects(acceptPacket([route],{run_id:item.run_id,proposal:{...received,finding_id:'other'}}),/outside/);
  assert.equal(ccAction({mode:'direct',cc:'sample',why:'fault',patch:'diff'},route),null);
});

test('raw Scheduler evidence cannot be routed as a CC, even with the right node',()=>{
  const route={run_id:'run',node_id:'node',finding_id:'host'};
  const call={id:'call',kind:'capsule_call_output',producer:'test.count',node_id:'node',host_record:'observation/host',
    release:digest('release')};
  const packet={run_id:'run',run:[call]};
  const diagnosis={owner:'cc',finding:'Incorrect output',citations:['call']};
  const action=executedCapsule(packet,diagnosis,route);
  assert.equal(action.cc,call.producer);
  assert.equal(action.parent_release,call.release);
  for (const owner of ['scheduler','insufficient_evidence','planner'])
    assert.equal(executedCapsule(packet,{...diagnosis,owner},route),null);
  for (const change of [{run_id:'other'},{node_id:'other'},{finding_id:'other'}])
    assert.equal(executedCapsule(packet,diagnosis,{...route,...change}),null);
  assert.equal(executedCapsule({...packet,run:[call,call]},diagnosis,route),null);
  assert.equal(executedCapsule({...packet,repository:{gap:'unverified'}},diagnosis,route),null);
  assert.equal(executedCapsule(packet,{...diagnosis,citations:[]},route),null);
});

test('submission socket treats EOF as a probe and reports missing enrollment for a real request',()=>{
  const invoke=input=>spawnSync(process.execPath,[fileURLToPath(new URL('./cc-handoff.mjs',import.meta.url))],
    {input,encoding:'utf8',env:{...process.env,RSI_CC_ROUTES:''}});
  const health=invoke('');
  assert.equal(health.status,0);
  assert.equal(health.stdout,'');
  const missing=invoke('{}');
  assert.equal(missing.status,1);
  assert.match(missing.stderr,/RSI_CC_ROUTES/);
  assert.match(JSON.parse(missing.stdout).error,/No CC routes/);
});
