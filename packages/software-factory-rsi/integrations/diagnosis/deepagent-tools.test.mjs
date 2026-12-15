import assert from 'node:assert/strict';
import test from 'node:test';
import {mkdtempSync,rmSync,writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import {diagnosisReader,runDeepAgent} from './deepagent.mjs';

const permitted={tools:true,webSearch:false,factoryQA:true,active:()=>true};
const msg=(name,argument)=>({type:'tool',name,argument});
test('long QA assignment, invalid lookup and temporary failure can recover on one bridge',async()=>{
  const received=[];
  const dispatch=diagnosisReader(permitted,async(name,query)=>{
    received.push({name,query});
    if(query==='pending')throw Object.assign(Error('retry'),{code:'EAGAIN'});
    return {evidence:'returned'};
  });
  const assignment='Measure the warm workload. '.repeat(75).trim();
  assert.deepEqual(await dispatch(msg('ask_factory_qa',assignment)),{evidence:'returned'});
  assert.equal(received[0].query,assignment);
  assert.equal((await dispatch(msg('ask_factory_qa','x'.repeat(8193)))).status,'invalid_argument');
  assert.equal((await dispatch(msg('search_corpus',{}))).status,'invalid_argument');
  assert.equal((await dispatch(msg('read_case_evidence','pending'))).retryable,true);
  assert.deepEqual(await dispatch(msg('read_case_evidence','report')),{evidence:'returned'});
  assert.equal(received.length,3);
});
test('unexpected messages, unavailable permission, revoked grants and integrity failures stay fatal',async()=>{
  const forbidden=diagnosisReader(permitted,async()=>{throw Error('Invalid evidence signature')});
  await assert.rejects(forbidden({type:'write',name:'read_case_evidence',argument:'report'}),/Unauthorized/);
  await assert.rejects(forbidden(msg('search_web','warmup')),/Unauthorized/);
  await assert.rejects(forbidden(msg('invented','report')),/Unauthorized/);
  await assert.rejects(forbidden(msg('read_case_evidence','report')),/signature/);
  await assert.rejects(diagnosisReader({...permitted,active:()=>false},async()=>({}))(msg('ask_factory_qa','report')),/expired/);
});

test('worker returns an accounted result after correcting a long tool call and a busy read',{skip:process.platform==='win32'},async t=>{
  const dir=mkdtempSync(join(tmpdir(),'diagnosis-protocol-'));
  const shim=join(dir,'receipt-worker.mjs');
  const original=process.env.RSI_DEEPAGENT_PYTHON;
  t.after(()=>{
    if(original) process.env.RSI_DEEPAGENT_PYTHON=original; else delete process.env.RSI_DEEPAGENT_PYTHON;
    rmSync(dir,{recursive:true,force:true});
  });
  writeFileSync(shim,`#!/usr/bin/env node
import assert from 'node:assert/strict';
import {createInterface} from 'node:readline';
const lines=createInterface({input:process.stdin})[Symbol.asyncIterator]();
const receive=async()=>JSON.parse((await lines.next()).value);
const send=msg=>console.log(JSON.stringify(msg));
async function query(name,argument){send({type:'tool',name,argument});return (await receive()).response;}
await receive();
send({type:'budget'});assert.equal((await receive()).authorized,true);
assert.equal((await query('ask_factory_qa','x'.repeat(9000))).status,'invalid_argument');
assert.equal((await query('ask_factory_qa','x'.repeat(600))).ok,true);
assert.equal((await query('read_case_evidence','transient')).retryable,true);
assert.equal((await query('read_case_evidence','report')).ok,true);
send({type:'result',text:'done',calls:[{input_tokens:100,output_tokens:10,cached_input_tokens:5}]});
process.exit(0);
`,{mode:0o700});
  process.env.RSI_DEEPAGENT_PYTHON=shim;
  const result=await runDeepAgent({input:'test',caseId:'test',modelId:'fixture',timeout:20000,maxContext:10000,
    tokenEstimate:2000,maxBuffer:64000,active:()=>true},async(name,query)=>{
    if (query==='transient') throw Object.assign(Error('busy'),{code:'SQLITE_BUSY'});
    return {ok:true};
  },{webSearch:false,factoryQA:true});
  assert.equal(result.text,'done');
  assert.deepEqual(result.usage,{input_tokens:100,output_tokens:10,cached_input_tokens:5});
  assert.equal(result.providerCalls.length,1);
});
