import test from 'node:test';
import assert from 'node:assert/strict';
import {digest} from '../rsi/records/index.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {control,tick} from './orchestrator.mjs';
import {retainEngineImprovement} from './engine-improvement.mjs';
import {InvestigationFeed} from './cockpit/investigations.mjs';
import {dirname} from 'node:path';

test('single-engine diagnosis delegates verified QA within its grant and replays without a second call',async t=>{
  const previousRuntime=process.env.RSI_DIAGNOSIS_RUNTIME, previousModel=process.env.RSI_DIAGNOSIS_MODEL;
  process.env.RSI_DIAGNOSIS_RUNTIME='deepagent';
  process.env.RSI_DIAGNOSIS_MODEL='fixture';
  t.after(()=>{
    if(previousRuntime===undefined) delete process.env.RSI_DIAGNOSIS_RUNTIME; else process.env.RSI_DIAGNOSIS_RUNTIME=previousRuntime;
    if(previousModel===undefined) delete process.env.RSI_DIAGNOSIS_MODEL; else process.env.RSI_DIAGNOSIS_MODEL=previousModel;
  });
  const {controller:c}=await fixture(t,{storeName:'controller'});
  c.store.appendEvent('workspace_config',{factoryId:c.factoryId});
  const route={run_id:'slow',task_id:'fixture-task',node_id:'build',finding_id:'target',
    direct:{cc:'engine.test',parent_release:digest('parent')}};
  c.store.transaction(()=>retainEngineImprovement(c,{source_id:'test',run_id:route.run_id,
    request_id:'labreq-'+digest('report').slice(0,24),report_sha256:digest('report'),receipt_sha256:digest('receipt')},
    {profile:'spark-gb10',engine_id:digest('engine'),release_digest:digest('release'),checks:[],
      results:[{metric:'decode_tokens_per_second',unit:'tokens/s',value:10,workload:'p512',
        test_id:'timing',arm:'candidate',pointer:'/body/results/0'}]}));
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:220000,days:1,expected:c.status().budget.id});
  const [event]=c.store.events({type:'engine_improvement_requested'});
  const request=event.payload;
  const qaUsage={input_tokens:221,cached_input_tokens:20,output_tokens:12};
  const diagnosisUsage={input_tokens:160,cached_input_tokens:30,output_tokens:40};
  let qaCalls=0,diagnosisCalls=0;
  const services={
    refresh:async()=>({stores:1}),ccRoutes:[route],diagnosisAuthenticate:async()=>{},
    ccLookup:async(run,query)=>{
      assert.equal(run,route.run_id);
      const body={route_pin:digest(route),run_id:run,task_id:route.task_id,node_id:route.node_id,
        finding_id:route.finding_id,query,total:1,truncated:false,
        candidates:[{cc:'engine.test',release:route.direct.parent_release,evidence_id:'verified'}]};
      return {...body,inventory_sha256:digest(body)};
    },
    factoryQA:async({question,caseId,readInventory,onProviderUsage})=>{
      qaCalls++;assert.equal(caseId,request.case_id);assert.match(question,/catalog/);
      const inventory=await readInventory({cc:'engine.test'});assert.equal(inventory.candidates[0].release,route.direct.parent_release);
      onProviderUsage(1,qaUsage);
      return {text:'Catalog contains engine.test.',status:'answered',evidence:[inventory],usage:qaUsage,providerCalls:[qaUsage]};
    },
    diagnosisModel:async(action,read)=>{
      diagnosisCalls++;assert.equal(action.factoryQA,true);assert.equal(action.active(),true);
      assert.equal((await read('read_case_evidence',digest('unrelated'))).data.status,'not_in_case');
      const result=await read('ask_factory_qa','What does the catalog confirm?');
      assert.equal(result.data.answer,'Catalog contains engine.test.');
      assert.equal(result.data.evidence[0].node_id,'build');
      await read('ask_factory_qa','What does the catalog confirm?');
      action.onProviderUsage(1,diagnosisUsage);
      return {text:JSON.stringify({observation_pointer:'/body/results/0',change:'Tune the engine build for decode.',evaluation:'Measure decode throughput and confirm exact output.',
        proposed_fix:'Ship this change.',cc_request:{mode:'direct',cc:'engine.test',why:'ship',patch:'diff --git a/test b/test'}}),
        usage:diagnosisUsage,providerCalls:[diagnosisUsage]};
    }
  };
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  assert.equal((await tick(c,'3',services)).state,'Watching for diagnosis requests');
  assert.equal(qaCalls,1);assert.equal(diagnosisCalls,1);
  const invocation=c.status().modelInvocations['diagnosis/'+request.key];
  assert.deepEqual(invocation.completion.usage,{input_tokens:381,cached_input_tokens:50,output_tokens:52});
  assert.equal(c.store.events({type:'diagnosis_provider_receipt'}).length,2);
  const feed=new InvestigationFeed(dirname(c.store.directory));
  try {
    const investigation=feed.read(request.case_id);
    assert.match(JSON.stringify(investigation),/Catalog contains engine.test/);
    assert.equal(investigation.status,'Improvement proposed');
    assert.equal(c.store.events({type:'engine_improvement_proposed'})[0].payload.case_id,request.case_id);
  } finally {feed.close();}
  for (const type of ['orchestration_fix','rsi_cc_submitted','iteration_session_opened'])
    assert.equal(c.store.events({type}).length,0);
});
