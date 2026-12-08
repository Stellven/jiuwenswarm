import test from 'node:test';
import assert from 'node:assert/strict';
import path from 'node:path';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {createRecord,digest} from '../rsi/records/index.js';
import {tick,control,parseDiagnosisResponse} from './orchestrator.mjs';
import {guidance,triage} from './observer_triage.mjs';
import {resumeMarkdownAction} from './markdown-action.mjs';
import {pendingCCLookup} from './cc-lookup-qa.mjs';

const usage={input_tokens:80,cached_input_tokens:0,output_tokens:20};
const candidate={cc:'factory.startup_probe',version:'1.0.0',release:'a'.repeat(64),
  source:'catalog',evidence_id:'b'.repeat(64),operations:[{name:'probe',description:'Check process startup'}]};

async function scenario(t,action,enrollment={},finding='The startup probe missed a valid result.') {
  const f=await fixture(t),c=f.controller;
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:400000,days:7,expected:c.status().budget.id});
  const guide=await guidance(c,'3'),item=triage(c,guide,()=>null).candidates[0];
  triage(c,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  const route={run_id:item.run_id,home:path.resolve('factory'),factoryPath:path.resolve('.'),
    task_id:'task',node_id:'node',finding_id:'factory-observation',...enrollment};
  const deliveries=[];
  const options={ccRoutes:[route],refresh:async()=>({stores:1}),
    model:async()=>({usage,text:JSON.stringify({finding,
      next_check:'Resolve capsule ownership.',cc_request:action})}),
    ccDeliver:async(run,p,route_pin)=>{deliveries.push(p);return {proposal_id:'proposal-'+p.cc,mode:p.mode,task_id:'task',node_id:'node',route_pin};}};
  const diagnosis=await tick(c,'3',options);
  assert.equal(diagnosis.state,'Diagnosis recorded.');
  const queued=c.store.events({type:'rsi_cc_lookup_requested'});
  assert.equal(queued.length,1);
  const ref=queued[0].payload.ref;
  const inventory=(query,candidates=[candidate],metadata={})=>{
    const snapshot={run_id:item.run_id,route_pin:digest(route),task_id:'task',node_id:'node',
      finding_id:route.finding_id,query,candidates,total:candidates.length,truncated:false,...metadata};
    return {...snapshot,inventory_sha256:digest(snapshot)};
  };
  return {...f,c,route,options,deliveries,ref,inventory};
}

async function cycle(c,options) {
  await tick(c,'3',options);
  await pendingCCLookup(c);
}

test('a receiver outage retries with backoff; ambiguous evidence waits for a catalog change',async t=>{
  const {c,options,inventory,ref,deliveries,setNow}=await scenario(t,{mode:'indirect',why:'Fix the startup probe'});
  const advance=ms=>setNow(new Date(c.now()+ms).toISOString());
  let reads=0,calls=0,available=false,identified=false;
  options.ccLookup=async(run,query)=>{
    reads++;
    if (!available) throw Error('Receiver offline');
    return inventory(query,identified?[candidate]:[]);
  };
  options.qaModel=async()=>{
    calls++;
    return {usage,text:JSON.stringify(identified?
      {status:'resolved',cc:candidate.cc,reason:'Startup operation is now registered.',evidence_ids:[candidate.evidence_id,ref.sha256]}:
      {status:'no_match',cc:null,reason:'No registered startup operation yet.',evidence_ids:[]})};
  };
  await cycle(c,options);
  assert.ok(reads>0);
  const initialReads=reads;
  available=true;
  await cycle(c,options);
  assert.equal(reads,initialReads);
  advance(65000);
  await cycle(c,options);
  assert.equal(calls,1);
  const firstProbe=reads;
  advance(65000);
  await cycle(c,options);
  assert.ok(reads>firstProbe);
  assert.equal(calls,1);
  assert.deepEqual(deliveries,[]);
  identified=true;
  advance(65000);
  for(let i=0;i<3 && !deliveries.length;i++) await cycle(c,options);
  assert.equal(calls,2);
  assert.deepEqual(deliveries.map(x=>x.cc),[candidate.cc]);
});

test('a nameless new capability can resume after QA verifies the missing operation and unused ID',async t=>{
  const {c,options,inventory,ref,deliveries}=await scenario(t,{mode:'new',why:'The node needs a startup check',
    capability:'Check process startup',operation:'probe'});
  const queries=[];
  options.ccLookup=async(run,query)=>{queries.push(query);return inventory(query,[]);};
  options.qaModel=async({input})=>{
    const snapshot=JSON.parse(input).inventory;
    return {usage,text:JSON.stringify({status:'resolved',cc:candidate.cc,reason:'No operation named probe is registered.',
      evidence_ids:[snapshot.inventory_sha256,ref.sha256]})};
  };
  for(let i=0;i<4 && !deliveries.length;i++) await cycle(c,options);
  assert.ok(queries.some(query=>query.operation==='probe'));
  assert.ok(queries.some(query=>query.cc===candidate.cc));
  assert.deepEqual(deliveries.map(x=>[x.mode,x.cc,x.capability]),[['new',candidate.cc,'Check process startup']]);
});

test('QA can inspect a capsule listed beyond the first catalog page',async t=>{
  const {c,options,inventory,ref,deliveries}=await scenario(t,{mode:'indirect',why:'Fix the startup probe'});
  const first={...candidate,cc:'factory.export',evidence_id:'c'.repeat(64)};
  options.ccLookup=async(run,query)=>query.cc===candidate.cc?inventory(query):
    inventory(query,[first],{cc_ids:[first.cc,candidate.cc],total:2,truncated:true,next_offset:1});
  const calls=[];
  options.qaModel=async({input})=>{
    const {inventory:seen}=JSON.parse(input);
    calls.push(seen.query);
    const reply=seen.truncated?{status:'inspect',cc:candidate.cc,reason:'Inspect the startup capsule in the ID index.'}:
      {status:'resolved',cc:candidate.cc,evidence_ids:[ref.sha256,candidate.evidence_id],reason:'The selected release declares the probe.'};
    return {usage,text:JSON.stringify(reply)};
  };
  for(let i=0;i<5 && !deliveries.length;i++) await cycle(c,options);
  assert.deepEqual(calls,[{},{cc:candidate.cc}]);
  assert.deepEqual(deliveries.map(p=>p.cc),[candidate.cc]);
});

test('a structured finding queues a nameless repair and submits it once after restart',async t=>{
  const finding={cause_class:'implementation',verified:'The startup probe missed a valid result.',
    evidence:{receipts:['startup-check']}};
  const {c,open,ref,options,inventory,deliveries}=await scenario(t,{mode:'indirect',why:'Fix the startup probe'},{},finding);
  assert.equal(c.store.resolve(ref).payload.content.summary,JSON.stringify(finding)+' Next check: Resolve capsule ownership.');
  options.ccLookup=async(run,query)=>inventory(query);
  let calls=0;
  options.qaModel=async()=>{calls++;return {usage,text:JSON.stringify({status:'resolved',cc:candidate.cc,
    evidence_ids:[candidate.evidence_id,ref.sha256],reason:'The deployed probe operation owns this check.'})};};
  const resumed=open();
  for(let i=0;i<4 && !deliveries.length;i++) await cycle(resumed,options);
  assert.equal(calls,1);
  assert.equal(deliveries.length,1);
  assert.equal(deliveries[0].cc,candidate.cc);
  assert.equal(deliveries[0].parent_release,candidate.release);
  assert.equal(resumed.store.events({type:'rsi_cc_submitted'}).length,1);
  await cycle(resumed,options);
  assert.equal(deliveries.length,1);
});

test('diagnosis requires finding text and a nonblank next check',()=>{
  const parse=(finding,next_check)=>parseDiagnosisResponse(JSON.stringify({finding,next_check}),{labRequested:true});
  for (const finding of [undefined,null,false,0,' ',[],['text'],{}, {verified:[' ',null]}]) {
    assert.equal(parse(finding,'Repeat the call.'),null);
  }
  assert.equal(parse({verified:'Measured twice.'},' '),null);
});

test('a QA call can remain in flight while an unrelated capsule request proceeds',async t=>{
  const {c,ref,route,options,inventory,deliveries}=await scenario(t,{mode:'indirect',why:'Determine the owner'});
  let started,release;
  const entered=new Promise(r=>{started=r;}), gate=new Promise(r=>{release=r;});
  options.ccLookup=async(run,query)=>inventory(query);
  options.qaModel=async()=>{started();await gate;return {usage,text:JSON.stringify({status:'ambiguous',cc:null,
    reason:'Awaiting the original operation record.',evidence_ids:[]})};};
  try {
    await tick(c,'3',options);
    await entered;
    const sibling=c.store.put(createRecord({factory_id:c.factoryId,kind:'artifact',refs:[ref],
      producer:{role:'orchestrator',skills:[],models:[]},payload:{artifact_type:'rsi_diagnosis_advisory',
      content:{summary:'A different capability is missing.',cc_request:{mode:'new',cc:'export_metrics',
        why:'Export the measured counters.',capability:'export',route_pin:digest(route)}}}}));
    c.store.appendEvent('rsi_cc_diagnosis_ready',{factory_id:c.factoryId,run_id:route.run_id,ref:sibling});
    await tick(c,'3',options);
    assert.deepEqual(deliveries.map(x=>x.cc),['export_metrics']);
  } finally {release();await pendingCCLookup(c);}
});

test('QA can name a direct repair only at its enrolled parent and preserves the submitted bytes',async t=>{
  const patch='--- a/probe.py\r\n+++ b/probe.py\r\n@@ -1 +1 @@\r\n-old\r\n+new\r\n';
  const direct={cc:candidate.cc,parent_release:candidate.release,check_profile:'startup_regression'};
  const {c,options,ref,inventory,deliveries,setNow}=await scenario(t,{mode:'direct',why:'Correct startup',patch},{direct});
  let row={...candidate,release:'d'.repeat(64)};
  options.ccLookup=async(run,query)=>inventory(query,[row]);
  options.qaModel=async()=>({usage,text:JSON.stringify({status:'resolved',cc:row.cc,
    evidence_ids:[ref.sha256,row.evidence_id],reason:'The probe declaration matches the finding.'})});
  await cycle(c,options);
  assert.equal(c.store.events({type:'rsi_cc_lookup_result'}).at(-1).payload.status,'ambiguous');
  assert.equal(deliveries.length,0);
  row=candidate;
  setNow(new Date(c.now()+65000).toISOString());
  for(let i=0;i<4 && !deliveries.length;i++) await cycle(c,options);
  assert.equal(deliveries.length,1);
  assert.equal(deliveries[0].parent_release,direct.parent_release);
  assert.equal(deliveries[0].check_profile,direct.check_profile);
  assert.deepEqual(Buffer.from(deliveries[0].patch_base64,'base64'),Buffer.from(patch));
});

test('new request can inspect an existing ID, then establish global operation absence before submission',async t=>{
  const {c,options,inventory,ref,deliveries}=await scenario(t,{mode:'new',why:'Need all batches',capability:'Include remainder'});
  const seen=[];
  options.ccLookup=async(run,query)=>{
    if(query.cc==='factory.all_batches'||query.operation)return inventory(query,[]);
    if(query.cc)return inventory(query,[candidate]);
    return inventory(query,[],{total:1,truncated:true,cc_ids:[candidate.cc]});
  };
  options.qaModel=async({input})=>{
    const {inventory:i,inspected_capsule}=JSON.parse(input);seen.push(i.query);
    const reply=i.query.operation ? {status:'resolved',cc:'factory.all_batches',reason:'No matching operation; proposed name is fresh.',evidence_ids:['sha256:'+ref.sha256,'sha256:'+i.inventory_sha256]}
      : i.query.cc ? {status:'inspect',operation:'all_batches',reason:'Check globally for this operation.'}
      : {status:'inspect',cc:candidate.cc,reason:'Check the existing candidate.'};
    if(i.query.operation)assert.equal(inspected_capsule.candidates[0].cc,candidate.cc);
    return {usage,text:JSON.stringify(reply)};
  };
  for(let i=0;i<6 && !deliveries.length;i++)await cycle(c,options);
  assert.deepEqual(seen,[{},{cc:candidate.cc},{operation:'all_batches'}]);
  assert.deepEqual(deliveries.map(x=>x.cc),['factory.all_batches']);
});

test('a malformed action retries from the saved Markdown and verified reuse survives restart',async t=>{
  const {controller:c,open}=await fixture(t);
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:150000,days:7,expected:c.status().budget.id});
  const route={run_id:'run',task_id:'task',node_id:'node',finding_id:'obs'};
  const markdown='The consumer needs the existing startup probe.';
  const ref=c.store.put(createRecord({factory_id:c.factoryId,kind:'artifact',producer:{role:'orchestrator',skills:[],models:[]},
    payload:{artifact_type:'rsi_diagnosis_advisory',content:{format:'text/markdown',markdown,summary:markdown,route_pin:digest(route)}}}));
  c.store.appendEvent('markdown_action_requested',{factory_id:c.factoryId,ref,route_pin:digest(route)});
  let calls=0;
  const services={authorized:()=>true,lookup:async(run,query)=>{
    const snap={...route,route_pin:digest(route),query,total:1,truncated:false,candidates:[candidate]};
    return {...snap,inventory_sha256:digest(snap)};
  },model:async({input})=>{
    const handoff=JSON.parse(input);
    assert.equal(handoff.markdown,markdown);calls++;
    if(calls===2)assert.match(handoff.validation_error,/why/);
    return {usage,text:JSON.stringify(calls===1?{}:{action:'reuse',cc:candidate.cc,operation:'probe',why:'The existing release fits.'})};
  }};
  await resumeMarkdownAction(c,[route],services);
  const resumed=open();
  await resumeMarkdownAction(resumed,[route],services);
  assert.equal(calls,2);
  assert.equal(resumed.store.events({type:'markdown_action_rejected'}).length,1);
  const [receipt]=resumed.store.events({type:'markdown_action_receipt'});
  assert.deepEqual(receipt.payload.ref,ref);
  assert.equal(receipt.payload.binding.release,candidate.release);
  assert.equal(resumed.store.events({type:'rsi_cc_diagnosis_ready'}).length,0);
});
