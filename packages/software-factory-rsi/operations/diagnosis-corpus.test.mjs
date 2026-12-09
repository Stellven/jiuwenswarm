import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,rmSync,writeFileSync} from 'node:fs';
import {tmpdir} from 'node:os';
import path from 'node:path';
import {lookupSymptom} from '../integrations/diagnosis/index.js';
import {readOnlyCodex} from '../integrations/m2/subscription.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {createRecord,digest} from '../rsi/records/index.js';
import {control,tick} from './orchestrator.mjs';
import {guidance,triage} from './observer_triage.mjs';
import {openRepair,attachSubmission,pollRepair} from './repair-cases.mjs';

test('automatic decode diagnosis receives cited corpus leads alongside the previous attempt',async t=>{
  const {controller:c}=await fixture(t);
  const cc='spark-llama-cross-build';
  const route={run_id:'previous-run',task_id:'previous-task',node_id:'build',finding_id:'previous-finding'};
  const artifact=(type,content)=>c.store.put(createRecord({factory_id:c.factoryId,kind:'artifact',
    payload:{artifact_type:type,content}}));
  const hypothesis='A larger batch size might recover the missing decode throughput.';
  const finding=artifact('rsi_diagnosis_advisory',{summary:hypothesis,cc_request:{cc,why:hypothesis}});
  const proposal=artifact('rsi_cc_proposal',{proposal:{cc,parent_release:digest('parent'),patch_sha256:digest('batch patch')}});
  openRepair(c,route,finding);
  const state=attachSubmission(c,route,finding,{ref:proposal,proposal_id:'previous-proposal'});
  await pollRepair(c,state,route,async()=>({route_pin:digest(route),proposal_id:'previous-proposal',rows:[
    {kind:'admitted',ref:'previous-admission'},{kind:'failed',ref:'previous-qualification',
      reason:'Parent release mismatch. The batch-size patch was never benchmarked.'}]}));

  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:190000,days:7,expected:c.status().budget.id});
  const guide=await guidance(c,'3'),item=triage(c,guide,()=>null).candidates[0];
  triage(c,guide,()=>({key:item.key,source_sha:item.source_ref.sha256,pin:guide.pin}));
  let sent,reply;
  // Explicit opt-in for a single metered real model call and its exact input/output.
  const proof=process.env.RSI_LIVE_CORPUS_PROOF_DIR;
  const result=await tick(c,'3',{refresh:async()=>({stores:1}),model:async action=>{
    sent=JSON.parse(action.input);
    if (!proof) return {text:JSON.stringify({finding:'Recorded the evidence',next_check:'Benchmark the pinned parent'}),
      usage:{input_tokens:12,cached_input_tokens:0,output_tokens:10}};
    const cwd=mkdtempSync(path.join(tmpdir(),'rsi-corpus-model-'));
    try {
      writeFileSync(path.join(proof,'diagnosis-input.json'),action.input);
      reply=await readOnlyCodex({...action,cwd});
      writeFileSync(path.join(proof,'diagnosis-reply.json'),JSON.stringify(reply,null,2));
      return reply;
    } finally {rmSync(cwd,{recursive:true,force:true});}
  }});
  assert.equal(result.state,'Diagnosis recorded.');
  assert.equal(sent.corpus.status,'matched');
  assert.match(sent.corpus.query,/decode/);
  assert.equal(sent.corpus.findings.length,3);
  assert.ok(sent.corpus.findings.every(row=>row.id && row.source.url && row.source.locator && row.source.sha256.length===64));
  assert.equal(sent.repair_history[0].hypothesis,hypothesis);
  assert.match(sent.repair_history[0].message,/never benchmarked/);
  const ref=c.status().modelInvocations['diagnosis/'+item.key].completion.resultRef;
  const corpusRef=c.store.resolve(ref).refs.find(r=>c.store.resolve(r).payload.artifact_type==='rsi_diagnosis_corpus');
  assert.deepEqual(c.store.resolve(corpusRef).payload.content,sent.corpus);
  if (proof) writeFileSync(path.join(proof,'diagnosis-receipt.json'),JSON.stringify({
    input_sha256:digest(JSON.stringify(sent)),key:'diagnosis/'+item.key,source_ref:item.source_ref,
    finding_ref:ref,corpus_ref:corpusRef,usage:reply.usage},null,2));
});

test('distinguish a corpus miss from an unavailable configured index',async()=>{
  const query={symptom:'zznonexistenttermzz',metrics:'',context:''};
  assert.equal((await lookupSymptom(query,{corpusPath:''})).status,'no_matches');
  assert.equal((await lookupSymptom(query,{corpusPath:path.join(tmpdir(),'missing-rsi-index','corpus.sqlite')})).status,'unavailable');
});
