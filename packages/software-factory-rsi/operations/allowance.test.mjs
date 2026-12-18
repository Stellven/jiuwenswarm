import test from 'node:test';
import assert from 'node:assert/strict';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {diagnosisRuntime} from '../integrations/diagnosis/deepagent.mjs';
import {grantAllowance} from './set_allowance.mjs';

test('human token grants preserve authority, preserve spending on edits and reject stale forms',async t=>{
  const {controller:initial,open,setNow}=await fixture(t);
  let controller=initial;
  const current=()=>controller.status().budget;
  const grant=(tokens,days=1)=>grantAllowance(controller,{expected:current().id,tokens,days});
  const ceiling=current().autonomy_level_ceiling;
  grant(100);
  assert.equal(current().autonomy_level_ceiling,ceiling);
  const expiry=current().expires_at;
  const request=key=>({key,model:'test',contextRefs:[],deadline:new Date(controller.now()+10000).toISOString(),
    tokenEstimate:100,limits:{timeout_ms:10000,max_output_bytes:200}});
  assert.throws(()=>controller.beginModelInvocation({...request('too-large'),tokenEstimate:101}),/estimated invocation/);
  assert.throws(()=>controller.charge({cost:{tokens:20,model_calls:1,spark_time_h:0,hidden_loop_queries:0}}),/metered Codex path/);
  controller.beginModelInvocation(request('test/one'));
  controller.completeModelInvocation('test/one',{usage:{input_tokens:90,cached_input_tokens:40,output_tokens:15},outcome:'completed'});
  assert.throws(()=>controller.beginModelInvocation(request('test/two')),/threshold/);
  assert.throws(()=>grant(95),/consumed/);
  assert.throws(()=>controller.setBudget({...current(),id:'ordinary',budget_unit:'prepaid'},{role:'human'}),/keeps its unit/);
  grant(150,30);
  controller=open();
  assert.equal(current().expires_at,expiry);
  assert.equal(current().spent.tokens,105);
  assert.equal(current().spent.model_calls,1);
  assert.throws(()=>grantAllowance(controller,{expected:'stale',tokens:1000,days:1}),/changed/);
  setNow(new Date(Date.parse(expiry)+1000).toISOString());
  grant(120);
  assert.equal(current().spent.tokens,0);
});

test('DeepAgent defaults to agent accounting and an explicitly chosen CLI lease stays compatible',async t=>{
  const key='RSI_DIAGNOSIS_RUNTIME',previous=process.env[key];
  delete process.env[key];
  t.after(()=>{if(previous===undefined) delete process.env[key]; else process.env[key]=previous;});
  const {controller,setNow}=await fixture(t);
  const grant=()=>grantAllowance(controller,{expected:controller.status().budget.id,tokens:1000,days:1});
  assert.equal(diagnosisRuntime(),'deepagent');
  grant();
  assert.equal(controller.status().budget.model_calls_unit,'agent_invocations');
  process.env[key]='codex';
  grant();
  const legacy=controller.status().budget;
  assert.equal(diagnosisRuntime(legacy),'codex');
  assert.equal(legacy.model_calls_unit,'codex_cli_invocations');
  delete process.env[key];
  grant();
  assert.equal(controller.status().budget.model_calls_unit,'codex_cli_invocations');
  setNow(new Date(Date.parse(legacy.expires_at)+1000).toISOString());
  grant();
  assert.equal(controller.status().budget.model_calls_unit,'agent_invocations');
});
