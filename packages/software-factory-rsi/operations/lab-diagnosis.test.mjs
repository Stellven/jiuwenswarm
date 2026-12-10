import assert from 'node:assert/strict';
import {execFileSync,spawn} from 'node:child_process';
import {createHash} from 'node:crypto';
import {mkdtempSync,mkdirSync,readFileSync,rmSync,writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {createInterface} from 'node:readline';
import {fileURLToPath} from 'node:url';
import {once} from 'node:events';
import test from 'node:test';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {control,tick} from './orchestrator.mjs';
import {guidance} from './observer_triage.mjs';
import {LabDiagnosisInbox,ingestLabQuestions} from './lab-diagnosis.mjs';
import {ReportHandoff} from './report-handoff.mjs';

const run='2fe87919a8a573b7ea8e9bbc',request='labreq-e97496589d3e3ae247e7b708';
const question='What explains the decode gain across the three MiMo workloads?';
const sha=s=>createHash('sha256').update(s).digest('hex');
const root=fileURLToPath(new URL('../../../',import.meta.url));
const python=process.env.RSI_REPORT_PYTHON||'python3';

function replayInFreshProcess(c,tmp,url) {
  const moduleUrl=name=>new URL(name,import.meta.url).href;
  const program=`
    import {Store} from ${JSON.stringify(moduleUrl('../rsi/store/index.js'))};
    import {Controller} from ${JSON.stringify(moduleUrl('../rsi/core/index.js'))};
    import {LabDiagnosisInbox} from ${JSON.stringify(moduleUrl('./lab-diagnosis.mjs'))};
    import {ReportHandoff} from ${JSON.stringify(moduleUrl('./report-handoff.mjs'))};
    import {tick} from ${JSON.stringify(moduleUrl('./orchestrator.mjs'))};
    const [state,operations,url,profile,now]=process.argv.slice(1);
    const store=new Store(state),handoff=new ReportHandoff(operations);
    try {
      const c=new Controller({store,factoryId:'factory',profile:JSON.parse(profile),now:()=>Number(now)});
      const reader=new LabDiagnosisInbox(url,operations+'/rsi.token');
      await reader.poll(c,handoff);
      if (reader.error) throw Error(reader.error);
      const result=await tick(c,'3',{refresh:()=>{throw Error('Repeated warmup');},model:()=>{throw Error('Repeated diagnosis');}});
      console.log(JSON.stringify([result.state,result.pending?.approval??null,store.events({type:'lab_diagnosis_handled'}).length]));
    } finally {handoff.close();store.close();}
  `;
  const replay=execFileSync(process.execPath,['--input-type=module','--eval',program,c.store.directory,tmp,url,
    JSON.stringify(c.profile),String(c.now())],{encoding:'utf8'});
  return JSON.parse(replay);
}

test('MiMo Lab request is approved in Manual mode and produces one linked finding across redelivery and restarts',async t=>{
  const tmp=mkdtempSync(path.join(tmpdir(),'lab-diagnosis-'));
  t.after(()=>rmSync(tmp,{recursive:true,force:true}));
  const env={...process.env,PYTHONPATH:root,PYTHONDONTWRITEBYTECODE:'1',FACTORY_LAB_TOKEN:'lab-test'};
  const py=(args,options={})=>execFileSync(python,['-B',...args],{env,encoding:'utf8',...options});
  const message=(sender,seq,type,body)=>({schema:'factory.lab-message/1',request_id:request,
    id:sender+'-'+String(seq).padStart(6,'0'),seq,sender,type,at:'2026-12-04T18:00:00Z',body,files:[]});
  // A small replay of the three published decode pairs is always runnable. Supply the
  // original report to exercise its exact canonical bytes, other metrics and attachments.
  const pairs=[['short-sensor-report',8.67064184614593,11.349435878936418],
    ['medium-inventory-notice',7.813800964202839,11.276358843092959],
    ['long-transport-ledger',7.711894908755311,11.246445092486985]];
  const sample=message('lab',2,'report',{request_id:request,package_id:'labpkg-fixture',
    results:pairs.flatMap(([workload,baseline,candidate])=>[baseline,candidate].map((value,i)=>({
      request:workload,metric:'decode',arm:i?'candidate':'control',unit:'tokens/s',value})))});
  const raw=process.env.RSI_MIMO_REPORT ? readFileSync(process.env.RSI_MIMO_REPORT,'utf8') :
    py(['-c','import json,sys; from jiuwenswarm.factory.lab_mailbox import canonical; print(canonical(json.load(sys.stdin)))'],{input:JSON.stringify(sample)});
  const report=JSON.parse(raw),digest=sha(raw);
  if (process.env.RSI_MIMO_REPORT) assert.equal(digest,'2db893602c18bd6db3e41c1ee1f325a23cbc764dcd9ef0a624bb18e5b41a57a0');
  const dir=path.join(tmp,'requests',request,'messages');
  mkdirSync(dir,{recursive:true});
  writeFileSync(path.join(dir,'../package.json'),'{}');
  for (const m of [message('factory',1,'request',{}),message('lab',1,'accepted',{}),report])
    writeFileSync(path.join(dir,m.id+'.json'),JSON.stringify(m));
  for (const role of ['factory','lab','rsi']) writeFileSync(path.join(tmp,role+'.token'),role+'-test');
  const server=spawn(python,['-B','-u','-m','jiuwenswarm.factory.lab_http','--mailbox',tmp,'--port','0',
    '--factory-token-file',path.join(tmp,'factory.token'),'--lab-token-file',path.join(tmp,'lab.token'),
    '--rsi-token-file',path.join(tmp,'rsi.token')],{env,stdio:['ignore','pipe','pipe']});
  t.after(()=>server.kill());
  const lines=createInterface({input:server.stdout});
  const [line]=await Promise.race([once(lines,'line'),once(server,'exit').then(()=>{throw Error('Mailbox failed to start');})]);
  const url=JSON.parse(line).url;
  const submit=()=>py(['-m','jiuwenswarm.factory.lab_agent','--mailbox',url,'--cache',tmp,'--state',tmp,'request-diagnosis',
    request,'--run-id',run,'--report-sha256',digest,'--question',question]);
  const endpoint=url+'/v1/requests/'+request+'/diagnoses';
  const headers={Authorization:'Bearer rsi-test'};
  assert.deepEqual(await (await fetch(endpoint,{headers})).json(),{requests:[]});
  assert.equal((await fetch(endpoint,{headers,method:'POST'})).status,403);
  assert.equal((await fetch(url+'/v1/requests/'+request+'/messages',{headers})).status,403);
  const post=url+'/v1/requests/'+request+'/messages';
  const bad={sender:'lab',type:'request_diagnosis',body:{run_id:run,question,report_sha256:'f'.repeat(64)}};
  const send=(role,msg)=>fetch(post,{method:'POST',headers:{Authorization:'Bearer '+role+'-test','Content-Type':'application/json'},
    body:JSON.stringify(msg)});
  assert.equal((await send('factory',bad)).status,403);
  assert.equal((await send('lab',bad)).status,409);
  assert.equal(JSON.parse(submit()).id,JSON.parse(submit()).id);
  const inbox=await (await fetch(endpoint,{headers})).json();
  assert.equal(sha(inbox.report),digest);
  assert.equal(inbox.requests.length,1);
  const after=Number(inbox.requests[0].message_id.slice(4));
  assert.deepEqual(await (await fetch(endpoint+'?after='+after,{headers})).json(),{requests:[]});
  const {controller,open}=await fixture(t);
  let c=controller, calls=0, handoff=new ReportHandoff(tmp);
  t.after(()=>handoff.close());
  const restart=()=>{handoff.close();handoff=new ReportHandoff(tmp);c=open();};
  // Start from the Factory handoff checkpoint already verified by the report reader.
  const packet={run_id:run,request_id:request,task_id:'mimo-changed-m2-20261204',package_id:report.body.package_id,
    release_digest:report.body.admission?.release_digest??null,report_status:'valid',artifact:{sha256:digest}};
  await handoff.handleVerified({controller:c,report:{packet,ref:{id:'m2-report/test',sha256:sha('fixture receipt')}}},
    'source',async()=>({status:'observed'}),async()=>'fixture',c.now());
  const item=handoff.readStatus().items[0];
  const openings=Object.keys(c.status().opportunityOpenings??{});
  assert.throws(()=>ingestLabQuestions(c,item,{...inbox,report:inbox.report+' '}),/digest/);
  ingestLabQuestions(c,item,{...inbox,requests:inbox.requests.map(m=>({...m,run_id:'f'.repeat(24)}))});
  assert.equal(c.store.events({type:'lab_diagnosis_requested'}).length,0);
  control(c,{action:'start',mode:'Manual',expected:c.status().budget.id,days:7,tokens:150000,modeVersion:'initial'});
  const services={refresh:async()=>({stores:1}),model:async({input})=>{
    calls++;
    assert.match(input,/11\.349435878936418/);assert.ok(input.includes(question));
    return {usage:{input_tokens:35,output_tokens:8,cached_input_tokens:0},
      text:'## Finding\nCandidate decode was higher in three measurements. Reproduce the placement.'};
  }};
  const step=async()=>{
    // Each step recreates the mailbox poller, as a restarted daemon does.
    const reader=new LabDiagnosisInbox(url,path.join(tmp,'rsi.token'));
    await reader.poll(c,handoff);
    assert.equal(reader.error,null);
    return tick(c,'3',services);
  };
  const first=await step();
  assert.equal(first.pending.kind,'diagnosis');assert.ok(first.pending.message.includes(question));
  assert.equal(calls,0);
  ingestLabQuestions(c,item,{...inbox,requests:[...inbox.requests,...inbox.requests]});
  restart();
  const second=await step();
  assert.deepEqual(first.pending,second.pending);assert.equal(calls,0);
  assert.deepEqual(replayInFreshProcess(c,tmp,url),['Waiting for operator approval.',first.pending.approval,0]);
  control(c,{action:'reply',...second.pending,text:'approve',expected:c.status().budget.id},await guidance(c,'3'));
  restart();
  assert.equal((await step()).state,'Diagnosis recorded.');
  restart();submit();
  assert.equal((await step()).state,'Watching for diagnosis requests');
  assert.equal(calls,1);
  assert.deepEqual(replayInFreshProcess(c,tmp,url),['Watching for diagnosis requests',null,1]);
  for (const type of ['lab_diagnosis_requested','lab_diagnosis_handled','orchestration_dispatch','orchestration_result'])
    assert.equal(c.store.events({type}).length,1,type);
  assert.equal(c.store.events({type:'observer_diagnosis_requested'}).length,0);
  const result=c.store.events({type:'orchestration_result'})[0].payload;
  const saved=c.store.resolve(result.ref).payload.content;
  assert.equal(saved.format,'text/markdown');
  assert.equal(saved.markdown,'## Finding\nCandidate decode was higher in three measurements. Reproduce the placement.');
  assert.equal(result.report_sha256,digest);assert.equal(result.request_id,request);
  const [labRef,corpusRef]=c.store.resolve(result.ref).refs;
  assert.deepEqual(labRef,c.store.events({type:'lab_diagnosis_requested'})[0].payload.source_ref);
  assert.equal(c.store.resolve(corpusRef).payload.artifact_type,'rsi_diagnosis_corpus');
  assert.deepEqual(c.store.resolve(corpusRef).refs,[labRef]);
  assert.equal(c.status().budget.spent.tokens,43);
  assert.deepEqual(Object.keys(c.status().opportunityOpenings??{}),openings);
});

test('Manual rejection survives redelivery of a valid Lab question',async t=>{
  const {controller:c,open}=await fixture(t);
  const raw=JSON.stringify({sender:'lab',type:'report',request_id:request,body:{request_id:request,package_id:'test',results:[]}});
  const item={source_id:'source',run_id:run,request_id:request,report_sha256:sha(raw),receipt_id:'test-receipt',
    receipt_sha256:sha('receipt'),package_id:'test',status:'observed'};
  c.store.appendEvent('factory_report_decision',{...item,factory_id:c.factoryId,decision:{status:'observed'}});
  const inbox={report:raw,requests:[{message_id:'lab-000002',run_id:run,report_sha256:sha(raw),question}]};
  ingestLabQuestions(c,item,inbox);
  control(c,{action:'start',mode:'Manual',expected:c.status().budget.id,days:7,tokens:100000,modeVersion:'initial'});
  const services={refresh:async()=>({stores:1}),model:()=>assert.fail('Unapproved model dispatch')};
  const {pending}=await tick(c,'3',services);
  control(c,{action:'reply',...pending,text:'reject',expected:c.status().budget.id},await guidance(c,'3'));
  const restarted=open();
  ingestLabQuestions(restarted,item,inbox);
  assert.equal((await tick(restarted,'3',services)).state,'Watching for diagnosis requests');
  assert.equal(restarted.store.events({type:'lab_diagnosis_handled'}).length,0);
  assert.equal(restarted.status().budget.spent.tokens,0);
});

for (const available of [true,false]) {
  test('Markdown selects only a saved original diff, matching attachment '+available,async t=>{
    const {controller:c,open}=await fixture(t);
    const directory=mkdtempSync(path.join(tmpdir(),'markdown-diff-'));
    t.after(()=>rmSync(directory,{recursive:true,force:true}));
    const bytes=Buffer.from('--- a/metric.txt\r\n+++ b/metric.txt\r\n@@ -1 +1 @@\r\n-before\r\n+après\r\n');
    const file=path.join(directory,'fix.diff');
    writeFileSync(file,bytes);
    const raw=JSON.stringify({sender:'lab',type:'report',request_id:request,
      body:{request_id:request,package_id:'test',results:[]},
      files:[{name:'fix.diff',sha256:available?sha(bytes):sha('different report attachment')}]});
    const item={source_id:'source',run_id:run,request_id:request,report_sha256:sha(raw),receipt_id:'test-receipt',
      receipt_sha256:sha('receipt'),package_id:'test',status:'observed'};
    c.store.appendEvent('factory_report_decision',{...item,factory_id:c.factoryId,decision:{status:'observed'}});
    ingestLabQuestions(c,item,{report:raw,requests:[{message_id:'lab-000002',run_id:run,report_sha256:sha(raw),question}]});
    control(c,{action:'start',mode:'Autonomous',expected:c.status().budget.id,days:7,tokens:180000,modeVersion:'initial'});
    const route={run_id:run,home:directory,task_id:'task',node_id:'node',finding_id:'obs',
      direct:{cc:'factory.metric',parent_release:sha('parent'),check_profile:'check_metric'},
      patch_evidence:{path:file,sha256:sha(bytes)}};
    const usage={input_tokens:40,cached_input_tokens:0,output_tokens:10};
    const deliveries=[];
    const services={ccRoutes:[route],refresh:async()=>({stores:1}),ccDeliver:async(run_id,p,route_pin)=>{
      deliveries.push(p);
      return {proposal_id:'factory-proposal',mode:p.mode,task_id:route.task_id,node_id:route.node_id,route_pin};
    },model:async({input})=>{
      const prompt=JSON.parse(input);
      if(!prompt.markdown){
        writeFileSync(file,'modified after diagnosis dispatch');
        return {usage,text:'The Lab recommends using its attached patch.'};
      }
      const reply={action:'direct',cc:'factory.metric',why:'Use the exact Lab attachment'};
      // A transcription must be refused even when a valid original exists.
      if(!prompt.validation_error)reply.patch='model-transcribed diff';
      return {usage,text:JSON.stringify(reply)};
    }};
    assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
    const resumed=open();
    await tick(resumed,'3',services);
    assert.equal(resumed.store.events({type:'markdown_action_receipt'})[0].payload.status,available?'queued':'rejected');
    assert.equal(deliveries.length,available?1:0);
    if(available){
      assert.equal(deliveries[0].patch_sha256,sha(bytes));
      assert.deepEqual(Buffer.from(deliveries[0].patch_base64,'base64'),bytes);
    }
  });
}
