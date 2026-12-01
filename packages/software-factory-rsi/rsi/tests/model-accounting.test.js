import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Controller } from '../core/index.js';
import { Store } from '../store/index.js';
import { createRecord } from '../records/index.js';

const zero={spark_time_h:0,tokens:0,model_calls:0,hidden_loop_queries:0};
const usage={input_tokens:60,cached_input_tokens:20,output_tokens:50};
function setup(t, changes={}) {
 const dir=mkdtempSync(join(tmpdir(),'rsi-model-accounting-'));let store=new Store(dir),time=Date.parse('2026-11-17T12:00:00Z');
 t.after(()=>{try{store.close();}catch{}rmSync(dir,{recursive:true,force:true});});
 const profile={},create=()=>new Controller({store,profile,factoryId:'factory',now:()=>time});let c=create();
 const budget={id:'budget/one',expires_at:'2026-11-17T13:00:00Z',spark_time_h:1,tokens:100,model_calls:3,hidden_loop_queries:{per_session:0,lifetime:0},concurrent_sessions:1,improver_share:0,autonomy_level_ceiling:'A1',model_budget_mode:'post_call_usage',model_calls_unit:'codex_cli_invocations',post_call:{max_invocation_seconds:60,max_context_bytes:10000,max_output_bytes:4096},...changes};
 c.setBudget(budget,{role:'human'});
 const contextRef=store.put(createRecord({id:'context',kind:'artifact',factory_id:'factory',payload:{artifact_type:'input',content:'Visible source-backed facts'}}));
 const request=(key='one')=>({key,model:'test-model',contextRefs:[contextRef],deadline:new Date(time+60000).toISOString(),limits:{timeout_ms:60000,max_output_bytes:4096}});
 return {get c(){return c;},get store(){return store;},budget,request,advance:ms=>{time+=ms;},reopen:()=>{store.close();store=new Store(dir);c=create();return c;},other:()=>create()};
}
const fails=(fn,code)=>assert.throws(fn,error=>error.code===code);

test('model intent survives real store restart and duplicate keys never reserve another invocation',t=>{
 const x=setup(t);const intent=x.c.beginModelInvocation(x.request());assert.equal(intent.status,'intent');assert.equal(intent.budgetId,'budget/one');assert.equal(intent.context_sha256.length,64);
 assert.equal(x.c.status().budget.spent.model_calls,1);assert.equal(x.c.status().budget.spent.tokens,0);
 x.reopen();fails(()=>x.c.beginModelInvocation(x.request()),'MODEL_REPLAY_REQUIRED');
 fails(()=>x.c.beginModelInvocation(x.request('two')),'MODEL_OUTCOME_UNKNOWN');assert.equal(x.c.status().budget.spent.model_calls,1);
});

test('unknown or invalid usage blocks all fresh reservations and budget replacement until exact receipt recovery',t=>{
 const x=setup(t);x.c.beginModelInvocation(x.request());x.c.markModelInvocationUnknown('one',{reason:'Process exited without durable usage'});x.reopen();
 fails(()=>x.c.charge({cost:zero}),'MODEL_OUTCOME_UNKNOWN');
 fails(()=>x.c.setBudget({...x.budget,id:'budget/two'},{role:'human'}),'BUDGET_REPLACEMENT_BLOCKED');
 for(const invalid of [null,{input_tokens:null,cached_input_tokens:0,output_tokens:1},{input_tokens:1,cached_input_tokens:2,output_tokens:1},{input_tokens:1,cached_input_tokens:0,output_tokens:-1},{input_tokens:1.1,cached_input_tokens:0,output_tokens:1},{input_tokens:Number.MAX_SAFE_INTEGER,cached_input_tokens:0,output_tokens:1}])fails(()=>x.c.completeModelInvocation('one',{usage:invalid,outcome:'invalid'}),'INVALID_MODEL_USAGE');
 assert.equal(x.c.status().budget.spent.tokens,0);assert.equal(x.c.status().modelInvocations.one.status,'outcome_unknown');
 x.c.completeModelInvocation('one',{usage:{input_tokens:5,cached_input_tokens:1,output_tokens:2},outcome:'invalid'});
 assert.equal(x.c.status().budget.spent.tokens,7);x.c.beginModelInvocation(x.request('two'));
});

test('completed usage may exceed final-call threshold and expiry; duplicate exact receipt never double charges',t=>{
 const x=setup(t);x.c.beginModelInvocation(x.request());x.advance(7200000);
 const receipt={usage,outcome:'completed'};const completed=x.c.completeModelInvocation('one',receipt);
 assert.equal(completed.token_overrun,10);assert.equal(x.c.status().budget.spent.tokens,110);
 x.reopen();x.c.completeModelInvocation('one',receipt);assert.equal(x.c.status().budget.spent.tokens,110);
 fails(()=>x.c.completeModelInvocation('one',{...receipt,outcome:'invalid'}),'MODEL_RECEIPT_CONFLICT');
 fails(()=>x.c.markModelInvocationUnknown('one',{reason:'late timeout'}),'MODEL_RECEIPT_CONFLICT');
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXPIRED');
 const successor={...x.budget,id:'budget/two',expires_at:'2026-11-18T13:00:00Z'};x.c.setBudget(successor,{role:'human'});
 x.c.completeModelInvocation('one',receipt);assert.equal(x.c.status().budget.spent.tokens,0);assert.equal(x.c.status().budgetHistory['budget/one'].spent.tokens,110);
});

test('token stop threshold and invocation partition limits apply before launching again',t=>{
 const x=setup(t,{tokens:10,model_calls:1});x.c.beginModelInvocation(x.request());x.c.completeModelInvocation('one',{usage:{input_tokens:8,cached_input_tokens:0,output_tokens:2},outcome:'completed'});
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXHAUSTED');assert.equal(x.c.status().budget.spent.model_calls,1);
});

test('invocation count stops fresh calls even when tokens remain',t=>{
 const x=setup(t,{tokens:10000,model_calls:1});x.c.beginModelInvocation(x.request());
 x.c.completeModelInvocation('one',{usage:{input_tokens:1,cached_input_tokens:0,output_tokens:1},outcome:'completed'});
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXHAUSTED');assert.equal(x.c.status().budget.spent.model_calls,1);assert.equal(x.c.status().budget.spent.tokens,2);
});

test('final-call partition overrun is retained and blocks only the exhausted budget partition',t=>{
 const x=setup(t,{improver_share:.5,model_calls:10,tokens:100});x.c.beginModelInvocation(x.request());
 const receipt=x.c.completeModelInvocation('one',{usage:{input_tokens:40,cached_input_tokens:5,output_tokens:20},outcome:'completed'});
 assert.equal(receipt.token_overrun,0);assert.equal(receipt.partition_token_overrun,10);
 fails(()=>x.c.beginModelInvocation(x.request('two')),'BUDGET_EXHAUSTED');
 x.c.beginModelInvocation({...x.request('improver'),scope:'improver'});assert.equal(x.c.status().budget.spent.model_calls,2);
});

test('stale controllers cannot race a second committed invocation',t=>{
 const x=setup(t),other=x.other();x.c.beginModelInvocation(x.request());fails(()=>other.beginModelInvocation(x.request('two')),'STALE_CONTROLLER');x.reopen();assert.equal(Object.keys(x.c.status().modelInvocations).length,1);assert.equal(x.c.status().budget.spent.model_calls,1);
});

test('post-call mode is explicit and rejects limits, expired deadlines and oversized contexts',t=>{
 const x=setup(t);
 fails(()=>x.c.setBudget({...x.budget,id:'bad',post_call:{...x.budget.post_call,max_context_bytes:0}},{role:'human'}),'INVALID_BUDGET');
 fails(()=>x.c.beginModelInvocation({...x.request(),limits:{timeout_ms:60001,max_output_bytes:4096}}),'MODEL_INVOCATION_LIMIT');
 fails(()=>x.c.beginModelInvocation({...x.request(),limits:{timeout_ms:60000,max_output_bytes:4097}}),'MODEL_INVOCATION_LIMIT');
 fails(()=>x.c.beginModelInvocation({...x.request(),deadline:'2026-11-17T12:02:00Z'}),'DEADLINE_EXCEEDED');
 fails(()=>x.c.beginModelInvocation({...x.request(),contextRefs:[{id:'context',sha256:'a'.repeat(64)}]}),'FORGED_REFERENCE');
 x.c.setBudget({...x.budget,id:'small',post_call:{...x.budget.post_call,max_context_bytes:1}},{role:'human'});
 fails(()=>x.c.beginModelInvocation(x.request()),'MODEL_CONTEXT_LIMIT');
 const ordinary={...x.budget,id:'ordinary'};delete ordinary.model_budget_mode;delete ordinary.model_calls_unit;delete ordinary.post_call;x.c.setBudget(ordinary,{role:'human'});
 fails(()=>x.c.beginModelInvocation(x.request()),'MODEL_BUDGET_MODE_REQUIRED');x.c.charge({cost:{...zero,tokens:10,model_calls:1}});assert.equal(x.c.status().budget.spent.tokens,10);
});
