import test from 'node:test';
import assert from 'node:assert/strict';
import {digest} from '../rsi/records/index.js';
import {fixture} from '../integrations/m2/test-support/iteration.mjs';
import {control,tick} from './orchestrator.mjs';
import {pendingBaselinePosts,confirmBaselinePost,retainSingleArm,singleArmMeasurements} from './single-arm.mjs';

const metric='decode_tokens_per_second';
const request={arms:{engine:{}},admitted_release_digest:digest('child'),lab_profile:'spark',
  comparison_plan:{primary:metric,scope_sha256:digest('scope'),arms:[{id:'engine',role:'candidate'}],
    metrics:{[metric]:{better:'higher',unit:'tokens/s',target:20}},tests:[{id:'bench',arms:['engine'],measure:[metric],requests:['p512']}]},
  report:{outcome:'completed',checks:[],not_run:[],setup:{profile:'spark',runner:'lab-worker',
    started_at:'2026-12-09T12:00:00Z',ended_at:'2026-12-09T12:01:00Z'},lab:{name:'lab'},
    results:[{test_id:'bench',arm:'engine',request:'p512',metric,unit:'tokens/s',samples:[9,10,11],report_pointer:'/body/results/0'}]}};
const lineage=id=>({source_id:'local',report_sha256:digest(id),run_id:id,request_id:'labreq-'+digest(id).slice(0,24)});

test('single-arm evidence keeps the declared metric boundary and target direction',()=>{
  const [cell]=singleArmMeasurements(request);assert.equal(cell.value,10);assert.equal(cell.goal,20);
  for(const mutate of [p=>p.report.results.push({...p.report.results[0]}),p=>p.report.not_run.push('missing'),
    p=>p.comparison_plan.metrics[metric].better='lower',p=>p.arms.other={},p=>p.report.results[0].metric='ttft_ms',
    p=>p.report.results[0].samples=[22]]) {
    const p=structuredClone(request);mutate(p);assert.deepEqual(singleArmMeasurements(p),[]);
  }
});
test('signal and resume stay read-only with an enrolled route and a model proposing a patch',async t=>{
  const {controller:c}=await fixture(t);
  const [cell]=singleArmMeasurements(request),original=lineage('slow');
  const ingest=(line,data)=>c.store.transaction(()=>retainSingleArm(c,line,data));
  ingest(original,cell);ingest(original,cell);ingest(lineage('repeat'),cell);
  assert.equal(c.store.events({type:'signal_diagnosis_requested'}).length,1);
  control(c,{action:'start',mode:'Autonomous',modeVersion:'initial',tokens:240000,days:1,expected:c.status().budget.id});
  const prompts=[],cc='engine.test';
  const services={refresh:async()=>({stores:1}),ccRoutes:[{run_id:'slow',direct:{cc,parent_release:digest('parent')}}],
    model:async({input})=>{prompts.push(JSON.parse(input));return {text:JSON.stringify({finding:'Investigate the decode gap',
      next_check:'Request a baseline',proposed_fix:'apply immediately',
      cc_request:{mode:'direct',cc,why:'try a patch',patch:'diff --git a/test b/test'}}),
      usage:{input_tokens:16,output_tokens:12,cached_input_tokens:0}};}};
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  const [wait]=pendingBaselinePosts(c);
  confirmBaselinePost(c,wait,'rsi-000001');confirmBaselinePost(c,wait,'rsi-000001');
  const reference=structuredClone(request);
  reference.comparison_plan.arms[0].role='baseline';
  reference.report.results[0].samples=[19,20,21];
  reference.report.setup.started_at='2026-12-09T12:05:00Z';
  reference.report.setup.ended_at='2026-12-09T12:06:00Z';
  const [ref]=singleArmMeasurements(reference);
  const differentRunner=structuredClone(reference);
  differentRunner.report.setup.runner='another-worker';
  ingest(lineage('different-runner'),singleArmMeasurements(differentRunner)[0]);
  ingest(lineage('wrong'),{...ref,scope:digest('another model')});
  ingest({...lineage('foreign'),source_id:'different-factory'},ref);
  assert.equal((await tick(c,'3',services)).state,'Watching for diagnosis requests');
  ingest(lineage('reference'),ref);
  assert.equal((await tick(c,'3',services)).state,'Diagnosis recorded.');
  assert.equal((await tick(c,'3',services)).state,'Watching for diagnosis requests');
  assert.equal(prompts.length,2);assert.equal(prompts[0].case_id,prompts[1].case_id);
  assert.ok(!prompts[0].cc_request_output);
  assert.ok(JSON.stringify(prompts[1].evidence).includes('Investigate the decode gap'));
  for(const type of ['orchestration_fix','rsi_cc_diagnosis_ready','rsi_cc_submitted','orchestration_repair_case','iteration_session_opened'])
    assert.equal(c.store.events({type}).length,0);
});
