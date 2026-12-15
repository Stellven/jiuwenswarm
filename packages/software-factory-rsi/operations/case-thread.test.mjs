import test from 'node:test';
import assert from 'node:assert/strict';
import {clarifyCase} from './case-evidence-brief.mjs';
import {digest} from '../rsi/records/index.js';
import {loadSkills} from '../rsi/skills/index.js';
import {createHash} from 'node:crypto';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {control,tick} from './orchestrator.mjs';
import {ingestLabQuestions} from './lab-diagnosis.mjs';
import {collectCaseAttachments,pendingCaseQA,pollCaseQA,receiveCaseQA,stageCaseQA} from './case-thread.mjs';

test('release 4 selects the metric-provenance revision and preserves earlier skill pins',async()=>{
  const old=await loadSkills({version:'3'}),current=await loadSkills({version:'4'});
  assert.deepEqual(current.filter(s=>s.name!=='diagnose'),old.filter(s=>s.name!=='diagnose'));
  assert.equal(old.find(s=>s.name==='diagnose').version,'2');
  assert.equal(current.find(s=>s.name==='diagnose').version,'3');
});

test('Lab QA waits across restart, authenticates the attachment and resumes Diagnosis once',async t=>{
  const previous=process.env.RSI_DIAGNOSIS_RUNTIME,model=process.env.RSI_DIAGNOSIS_MODEL;
  process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';
  process.env.RSI_DIAGNOSIS_MODEL='test';
  t.after(()=>{for(const [k,v] of [['RSI_DIAGNOSIS_RUNTIME',previous],['RSI_DIAGNOSIS_MODEL',model]]) {
    if(v===undefined) delete process.env[k]; else process.env[k]=v;
  }});
  const f=await fixture(t);
  let c=f.controller;
  const hash=x=>createHash('sha256').update(x).digest('hex');
  const request_id='labreq-fixture',run_id='fixture-run',package_id='pkg';
  const summary=JSON.stringify({measurement_semantics:{latency:{boundary:'server_prompt_eval_ms',timing_source:'server_timings.prompt_ms'}}});
  const report=JSON.stringify({type:'report',sender:'lab',request_id,body:{package_id,request_id,results:[{metric:'latency',value:37,unit:'ms'}]},
    files:[{name:'summary.json',sha256:hash(summary)}]});
  const item={factory_id:c.factoryId,status:'observed',comparison_refs:[],request_id,run_id,package_id,task_id:'task',source_id:'source',
    receipt_id:'receipt',receipt_sha256:hash('receipt'),report_sha256:hash(report)};
  c.store.appendEvent('factory_report_decision',{...item,decision:{status:'observed'}});
  ingestLabQuestions(c,item,{report,requests:[{message_id:'lab-000001',question:'Explain latency',run_id,report_sha256:item.report_sha256}]});
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',expected:c.status().budget.id,days:1,tokens:220000});
  const usage={input_tokens:52,cached_input_tokens:0,output_tokens:7};
  let turns=0;
  const route={run_id,task_id:'task',node_id:'build',finding_id:'finding'};
  const services={ccRoutes:[route],refresh:async()=>({stores:1}),diagnosisAuthenticate:async()=>{},diagnosisModel:async(action,read)=>{
    const input=JSON.parse(action.input);
    if (++turns===1) {
      await read('request_lab_qa','What was measured?');
      return {text:'Provisional: client latency.',usage};
    }
    assert.ok(input.case_thread.some(row=>row.text==='Provisional: client latency.'));
    assert.ok(input.case_thread.some(row=>row.role==='QA'&&row.text==='Server prompt time.'));
    if (turns===2) {
      const definitions=input.case_summary.proven.find(p=>p.kind==='Lab report definitions');
      assert.equal(definitions.receipt.lab_summary_sha256,hash(summary));
      const reply=await read('ask_orchestrator','Which receipt defines server_prompt_eval_ms?');
      assert.equal(reply.data.entries[0].receipt.lab_summary_sha256,hash(summary));
      assert.equal(clarifyCase(c,'another case','server_prompt_eval_ms').data.status,'not_established');
      assert.match(JSON.stringify(input.evidence),/server_prompt_eval_ms/);
      assert.equal((await read('ask_factory_qa','Which release was selected?')).status,'qa_handoff');
      return {text:'Which release was selected?',usage};
    }
    assert.ok(input.case_thread.some(row=>row.role==='Orchestrator' && row.question==='Which receipt defines server_prompt_eval_ms?'));
    assert.ok(input.case_thread.some(row=>row.role==='Factory QA' && row.text==='Verified capsule inventory.'));
    return {text:'Correction: server prompt time.',usage};
  }};
  assert.equal((await tick(c,'3',services)).state,'Waiting for QA.');
  const [wait]=pendingCaseQA(c);
  c=f.open();
  assert.equal((await tick(c,'3',services)).case_id,wait.case_id);
  assert.throws(()=>stageCaseQA(c,wait,report,summary+' '),/digest/);
  assert.throws(()=>stageCaseQA(c,{...wait,case_id:'other'},report,summary),/Unknown/);
  let deliveries=0;
  await collectCaseAttachments(c,[wait],{report:async()=>({report,summary:summary+' '})});
  assert.equal(c.store.events({type:'case_qa_attachment'}).length,0);
  const source={report:async sha=>{deliveries++;assert.equal(sha,item.report_sha256);return {report,summary};}};
  await collectCaseAttachments(c,[wait],source);
  await collectCaseAttachments(c,[wait],source);
  assert.equal(deliveries,1);
  assert.equal(c.store.events({type:'case_qa_attachment'}).length,1);
  assert.deepEqual(stageCaseQA(c,wait,report,summary),c.store.events({type:'case_qa_attachment'})[0].payload.ref);
  const reply=await pollCaseQA(c,[wait],async action=>{
    assert.match(action.input,/server_timings.prompt_ms/);
    return {text:'Server prompt time.',usage};
  });
  assert.throws(()=>receiveCaseQA(c,{...wait,ref:wait.prior_ref}),/Unmatched/);
  c=f.open();
  assert.equal(receiveCaseQA(c,{...wait,ref:reply.ref}).replayed,true);
  assert.equal((await tick(c,'3',services)).state,'Waiting for QA.');
  const [factoryWait]=pendingCaseQA(c);
  assert.equal(factoryWait.factory_route_pin,digest(route));
  assert.equal(await pollCaseQA(c,[factoryWait],undefined,{ccRoutes:[{...route,node_id:'wrong'}]}),null);
  assert.throws(()=>stageCaseQA(c,factoryWait,report,summary),/Factory QA/);
  c=f.open();
  let qaCalls=0;
  const resumed=await pollCaseQA(c,[factoryWait],undefined,{ccRoutes:[route],factoryQA:async grant=>{
    assert.equal(grant.timeout,120000);
    assert.equal(grant.active(),true);
    assert.equal(grant.prefetch,true);
    qaCalls++;
    return {text:'Verified capsule inventory.',status:'answered',evidence:[],usage};
  }});
  assert.equal(qaCalls,1);
  assert.equal(receiveCaseQA(c,{...factoryWait,ref:resumed.ref}).replayed,true);
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  assert.equal(receiveCaseQA(c,{...wait,ref:reply.ref}).replayed,true);
  assert.deepEqual(pendingCaseQA(c),[]);
  const resumes=c.store.events({type:'lab_diagnosis_requested'}).map(e=>e.payload).filter(r=>r.case_id===wait.case_id && r.thread_receipt);
  assert.deepEqual(resumes.map(r=>r.key),[reply.resume_key,resumed.resume_key]);
  assert.equal(turns,3);
  assert.equal(c.store.events({type:'case_qa_reply'}).length,2);
});
