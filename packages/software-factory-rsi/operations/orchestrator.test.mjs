import test from 'node:test';
import assert from 'node:assert/strict';
import {execFileSync,spawn} from 'node:child_process';
import {once} from 'node:events';
import {mkdirSync,mkdtempSync,readFileSync,rmSync,writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {fileURLToPath} from 'node:url';
import {setTimeout as delay} from 'node:timers/promises';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {main as rsi} from '../rsi/cli/index.js';
import {triage,guidance} from './observer_triage.mjs';
import {tick,control} from './orchestrator.mjs';
import {openWorkspace} from './workspace.mjs';

test('stdin Start sets an allowance at A0 and warmup waits for current corroborated stores',async t=>{
  const temp=mkdtempSync(path.join(tmpdir(),'rsi-ops-'));
  const directory=path.join(temp,'operations'), factory=path.join(temp,'factory');
  const status=path.join(directory,'view','status.json');
  mkdirSync(factory,{recursive:true});
  mkdirSync(path.dirname(status),{recursive:true});
  writeFileSync(path.join(factory,'README.md'),'# Factory\nA Studio reads Scheduler run reports.\n');
  let c;
  t.after(()=>{c?.store.close();rmSync(temp,{recursive:true,force:true});});
  let initialized;
  await rsi(['init','--factory',factory,'--workspace',path.join(directory,'controller')],{write:value=>{initialized=value;}});
  assert.equal(initialized.status,'budget_required');
  const script=fileURLToPath(new URL('orchestrator.mjs',import.meta.url));
  const input={action:'start',expected:null,tokens:150000,days:7,mode:'Manual',modeVersion:'initial'};
  const {start:epoch,startedAt}=JSON.parse(execFileSync(process.execPath,[script,'control'],{
    encoding:'utf8',input:JSON.stringify(input),env:{...process.env,RSI_OPERATIONS_DIR:directory}}));
  ({controller:c}=openWorkspace(directory));
  assert.equal(c.status().level,'A0');
  assert.equal(c.status().budget.autonomy_level_ceiling,'A1');
  await assert.rejects(tick(c,'3',{directory}),/fresh Studio/);
  assert.equal(readFileSync(path.join(directory,'orchestrator','discover'),'utf8'),epoch);
  const snapshot={at:startedAt,topology_epoch:epoch,
    studios:[{root:'/fixture',origin_root:'/origin',active:true,runs:['run']}],
    observers:[{root:'/fixture',origin_root:'/origin',read_only:true,running:true,runs:[{id:'run'}]}]};
  for(const invalid of [
    {...snapshot,topology_epoch:'earlier-start'},
    {...snapshot,at:new Date(Date.parse(startedAt)-1).toISOString()},
    {...snapshot,observers:[{...snapshot.observers[0],read_only:false}]},
    {...snapshot,observers:[{...snapshot.observers[0],origin_root:'/other'}]},
    {...snapshot,observers:[{...snapshot.observers[0],runs:[{id:'another-run'}]}]},
  ]) {
    writeFileSync(status,JSON.stringify(invalid));
    await assert.rejects(tick(c,'3',{directory}),/fresh Studio/);
    assert.equal(c.store.events({type:'map_published'}).length,0);
  }
  writeFileSync(status,JSON.stringify(snapshot));
  assert.equal((await tick(c,'3',{directory})).state,'Watching for diagnosis requests');
  assert.equal(c.status().level,'A1');
  assert.equal(c.status().readiness.read_runs.status,'verified');
  c.store.close();
  ({controller:c}=openWorkspace(directory));
  assert.equal((await tick(c,'3',{directory})).state,'Watching for diagnosis requests');
  assert.equal(c.store.events({type:'map_published'}).length,1);
  assert.equal(c.store.events({type:'orchestration_warm'}).length,1);
  const daemon=spawn(process.execPath,[script,'daemon'],{env:{...process.env,RSI_OPERATIONS_DIR:directory},stdio:'ignore'});
  const stopped=once(daemon,'exit');
  try {
    const file=path.join(directory,'orchestrator','status.json');
    let published;
    for (let attempt=0;attempt<50 && !published && daemon.exitCode===null;attempt++) {
      try {published=JSON.parse(readFileSync(file,'utf8'));}
      catch (error) {if (error.code!=='ENOENT') throw error;}
      if (!published) await delay(50);
    }
    assert.equal(published?.state,'Watching for diagnosis requests');
    assert.equal(published.logs.filter(entry=>entry.type==='warm').length,1);
  } finally {
    daemon.kill();
    await stopped;
  }
});

for(const mode of ['Manual','Autonomous']) test(mode+' resumes one diagnosis from its durable request',async t=>{
  const {controller,open}=await fixture(t);
  let c=controller, warmups=0,calls=0;
  const services={refresh:async()=>{warmups++;return {stores:1};},model:async()=>{
    calls++;return {text:JSON.stringify({finding:'Lower throughput in the approved fixture.',next_check:'Inspect the target.',proposed_fix:'Adjust the pinned fixture target.'}),
      usage:{input_tokens:30,cached_input_tokens:5,output_tokens:8}};
  }};
  assert.equal((await tick(c,'3',services)).state,'Ready to start');
  control(c,{action:'start',expected:c.status().budget.id,tokens:150000,days:7,mode,modeVersion:'initial'});
  const guide=await guidance(c,'3'),item=triage(c,guide,()=>null).candidates[0];
  triage(c,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  if(mode==='Manual') {
    const first=await tick(c,'3',services);
    assert.ok(first.pending,first.state); assert.equal(calls,0);
    c=open();
    const next=await tick(c,'3',services);
    assert.deepEqual(next.pending,first.pending);
    const reply={action:'reply',...next.pending,expected:c.status().budget.id,text:'approve'};
    control(c,{action:'mode',mode,modeVersion:'initial',expected:reply.expected,tokens:160000,days:7});
    assert.throws(()=>control(c,reply,guide),/Allowance changed/);
    assert.throws(()=>control(c,{...reply,expected:c.status().budget.id},guide),/proposal has changed/);
    const fresh=(await tick(c,'3',services)).pending;
    assert.notEqual(fresh.approval,next.pending.approval);
    assert.equal(calls,0);
    control(c,{...reply,...fresh,expected:c.status().budget.id},guide);
  }
  c=open();
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  c=open();
  if(mode==='Manual') {
    const {pending}=await tick(c,'3',services);
    assert.equal(pending.kind,'fix');
    control(c,{action:'reply',...pending,expected:c.status().budget.id,text:'approve'});
    assert.throws(()=>control(c,{action:'reply',...pending,expected:c.status().budget.id,text:'approve'}));
  } else {
    // A concurrently retained legacy request can refer to the same evidence under another key.
    const {evidence_key,...request}=c.store.events({type:'observer_diagnosis_requested'}).at(-1).payload;
    c.store.appendEvent('observer_diagnosis_requested',{...request,key:evidence_key},{id:'observer-diagnosis/'+evidence_key});
  }
  assert.equal((await tick(c,'3',services)).state,'Watching for diagnosis requests');
  assert.equal(calls,1);assert.equal(warmups,1);
  assert.equal(c.status().budget.spent.tokens,38);
  assert.equal(c.store.events({type:'observer_diagnosis_handled'}).length,1);
  assert.equal(c.store.events({type:'orchestration_fix_decision'}).length,1);
});

test('uncertain Codex usage survives a restart without replaying the request',async t=>{
  const {controller:c,open}=await fixture(t);
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:150000,days:7,expected:c.status().budget.id});
  const guide=await guidance(c,'3'),item=triage(c,guide,()=>null).candidates[0];
  triage(c,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  let calls=0;
  const services={refresh:async()=>({stores:1}),model:async()=>{calls++;throw Error('Lost usage receipt');}};
  await assert.rejects(()=>tick(c,'3',services),/Lost usage receipt/);
  assert.match((await tick(open(),'3',services)).state,/reconciliation/);
  assert.equal(calls,1);
});

test('a failed account preflight does not leave an ambiguous invocation',async t=>{
  const {controller:c}=await fixture(t);
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:150000,days:7,expected:c.status().budget.id});
  const guide=await guidance(c,'3'),item=triage(c,guide,()=>null).candidates[0];
  triage(c,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  const services={refresh:async()=>({stores:1}),authenticate:async()=>{throw Error('Sign in required');},
    model:async()=>({text:'{"finding":"Evidence","next_check":"Confirm"}',
      usage:{input_tokens:10,cached_input_tokens:0,output_tokens:3}})};
  await assert.rejects(tick(c,'3',services),/Sign in required/);
  assert.equal(c.store.events({type:'model_invocation_intent'}).length,0);
  assert.equal((await tick(c,'3',{...services,authenticate:async()=>{}})).state,'Diagnosis recorded.');
  assert.equal(c.status().budget.spent.tokens,13);
});

test('an estimate that cannot fit prevents dispatch and an overrun stops further spending',async t=>{
  const {controller:c}=await fixture(t);
  const {modeVersion}=control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:100,days:7,expected:c.status().budget.id});
  const guide=await guidance(c,'3'),item=triage(c,guide,()=>null).candidates[0];
  triage(c,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  let calls=0;
  const services={refresh:async()=>({stores:1}),model:async()=>{
    calls++;
    return {text:'{"finding":"Evidence","next_check":"Check","proposed_fix":"Fix"}',
      usage:{input_tokens:150000,cached_input_tokens:5,output_tokens:8}};
  }};
  assert.match((await tick(c,'3',services)).state,/budget cannot cover/);
  assert.equal(calls,0);
  control(c,{action:'mode',mode:'Autonomous',modeVersion,expected:c.status().budget.id,tokens:150000,days:7});
  assert.match((await tick(c,'3',services)).state,/exceeded the estimated diagnosis cost/);
  assert.equal(c.status().budget.spent.tokens,150008);
  assert.equal((await tick(c,'3',services)).state,'Waiting for token allowance');
  assert.equal(calls,1);
  assert.equal(c.store.events({type:'orchestration_fix'}).length,0);
});
