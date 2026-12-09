import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdtempSync, mkdirSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Controller } from '../../../rsi/core/index.js';
import { createRecord, digest } from '../../../rsi/records/index.js';
import { loadSkills } from '../../../rsi/skills/index.js';
import { Store } from '../../../rsi/store/index.js';
import { comparisonKey, evaluateOpportunity } from '../../../rsi/workflow/evidence.js';
import { artifact, localSignal, prepareAssessmentTarget } from '../assess.js';
import { submitReproduction } from '../reproduction.js';

export const deadline = '2099-01-01T00:00:00Z';
export const diagnosisCost = {spark_time_h:1,tokens:0,model_calls:0,hidden_loop_queries:0};
export const attemptCost = {spark_time_h:1,tokens:40000,model_calls:2,hidden_loop_queries:0};
export const sessionCost = {spark_time_h:2,tokens:80000,model_calls:4,hidden_loop_queries:0};
const recipeDirectory = 'jiuwenswarm/factory/labkit/cross';
export const mutable = recipeDirectory + '/build-llama-server.sh';
export const protectedFile = recipeDirectory + '/protocol.txt';
export const declarationPath = recipeDirectory + '/rsi-change-scope.json';

export async function fixture(t,{ceiling='A2',readOnly=false,storeName='state'}={}) {
  const directory = mkdtempSync(join(tmpdir(),'m2-private-iteration-'));
  const factoryPath = join(directory,'factory');
  mkdirSync(join(factoryPath,recipeDirectory),{recursive:true});
  const git = (...args) => execFileSync('git',['-c','user.name=RSI Fixture','-c','user.email=rsi@example.test',
    '-c','core.autocrlf=false','-c','commit.gpgsign=false',...args],{cwd:factoryPath,encoding:'utf8',windowsHide:true}).trim();
  git('init','-q');
  writeFileSync(join(factoryPath,mutable),'#!/bin/sh\nprintf body\n');
  writeFileSync(join(factoryPath,protectedFile),'immutable protocol\n');
  writeFileSync(join(factoryPath,declarationPath),JSON.stringify({
    schema:'software-factory-rsi/m2-author-change-scope/1',object_id:'spark-llama-cross-build',target_kind:'cc',
    evolution:{rsi:'propose',may_change:['files:build-llama-server.sh','files:protocol.txt']},protected_paths:['protocol.txt'],
  }));
  git('add',recipeDirectory);
  git('commit','-qm','Pin source and author scope');
  const revision = git('rev-parse','HEAD');
  // Uncommitted authorization never enters the observation record.
  writeFileSync(join(factoryPath,declarationPath),'{}');

  let store;
  let now = Date.parse('2098-01-01T00:00:00Z');
  const profile = {opportunity:{min_runs:3,min_distinct_tasks:2,headroom_minimum:0.1},
    onboarding:{inspection_wall_minutes:1},ledger:{retirement_window_sessions:3,unmeasured_failures_shown:2}};
  const open = () => {
    store?.close();
    store = new Store(join(directory,storeName));
    return new Controller({store,profile,factoryId:'factory',now:() => now});
  };
  const controller = open();
  t.after(() => {store.close(); rmSync(directory,{recursive:true,force:true});});
  controller.setBudget({id:'grant',spark_time_h:8,tokens:200000,model_calls:10,
    hidden_loop_queries:{per_session:0,lifetime:0},concurrent_sessions:1,improver_share:0,
    autonomy_level_ceiling:ceiling,expires_at:deadline},{role:'human'});
  const put = ({id,kind,payload,refs=[],role='controller'}) => store.put(createRecord({
    id,kind,payload,refs,factory_id:'factory',producer:{role,skills:[],models:[]},
  }));
  const publishMap = id => {
    const ref = put({id,kind:'factory_map_snapshot',payload:{sources:[],findings:[],readiness:[],mapping:[],gaps:[]}});
    store.appendEvent('map_published',{ref});
    return ref;
  };
  const mapRef = publishMap('initial-map');
  const adapterRef = artifact(controller,'adapter',{version:'fixture/1'});
  const policyRef = artifact(controller,'policy',{version:'fixture/1'});
  controller.setReadiness('read_runs','verified',{map_ref:mapRef});
  controller.advanceAutonomy('A1',{mapRef});
  const reviewedTarget = {id:'spark-llama-cross-build',kind:'cc',target_ref:{id:'upstream',sha256:'a'.repeat(64)},factory_revision:revision,
    paths:[mutable,protectedFile],headroom_minimum:0.1,mandatory_checks:[{test_id:'test',check:'output'}],
    ...(readOnly ? {} : {mutable_paths:[mutable],author_declaration:declarationPath})};
  const config = {factoryPath,profile};
  const target = await prepareAssessmentTarget({controller,config,target:reviewedTarget});
  const metric = {quantity:'decode_tokens_per_second',unit:'tokens/s',boundary:'server_decode_after_first_token',aggregation:'median',direction:'higher',
    status:'measured',value:10,conditions:{workload:'fixed',protocol:'bench',hardware:'fixture',model:'small',
      report_setup:{profile:'spark-gb10',runner:'fixture',deviations:[]}}};
  const observed = localSignal(controller,{id:'run-1',task_id:'task-1'},
    {metric,baseline:{...metric,value:20},environment_ref:{id:'env',sha256:'b'.repeat(64)}},target);
  const {target_ref:targetRef,profile_ref:profileRef,environment_ref:environmentRef} = observed;
  controller.setReadiness('submit_lab_experiment','verified',{map_ref:mapRef,adapter_ref:adapterRef,environment_ref:environmentRef});
  const candidate = {...observed,symptom:'lower decode throughput',runs:['run-1','run-2','run-3'],
    tasks:['task-1','task-2'],trigger:'rsi_selected',status:'candidate'};
  candidate.key = comparisonKey(candidate,candidate);
  candidate.id = 'opportunity/' + digest(candidate.key);
  const budgetRef = controller.status().budgetRef;
  const candidateRef = artifact(controller,'m2_opportunity_assessment',evaluateOpportunity(candidate,{
    budget:{state:controller.status(),now,diagnosisCost,sessionCost},
  },profile),[targetRef,profileRef,environmentRef,budgetRef]);
  const inputsRef = artifact(controller,'m2_approved_development_inputs',{workload:'fixed'});
  const specimen = {candidate_ref:candidateRef,budget_ref:budgetRef,parent_ref:targetRef,profile_ref:profileRef,
    environment_ref:environmentRef,inputs_ref:inputsRef,selector:{lab:{name:'fixture-lab',kind:'external'},request:null,
      quantity:metric.quantity,unit:metric.unit,boundary:metric.boundary,aggregation:metric.aggregation,direction:metric.direction},
    producer:{task_id:'held-out',package_id:'bench-package',run_id:'reproduction-1',test_id:'test',arm:'B',request:null,
      metric:metric.quantity,mandatory_checks:reviewedTarget.mandatory_checks,guards:[]},
    diagnosis_cost:diagnosisCost,session_cost:sessionCost,deadline};
  const specimenRef = artifact(controller,'m2_reproduction_plan',specimen,
    [candidateRef,budgetRef,targetRef,profileRef,environmentRef,inputsRef]);
  const proof = artifact(controller,'rsi_opportunity_reproduction',{candidate_id:candidate.id,comparison_key:candidate.key,
    run_id:specimen.producer.run_id,parent_ref:targetRef,environment_ref:environmentRef,inputs_ref:inputsRef,
    inputs_approved:true,symptom_reproduced:true,headroom:0.5,parent_mandatory_passed:true,
    measurement:{metric},baseline:{metric:{...metric,value:20}}},
  [targetRef,environmentRef,inputsRef],'lab');
  const skills = (await loadSkills()).filter(skill => ['make-change','critic'].includes(skill.name));
  const improverRefs = skills.map(skill => artifact(controller,'rsi_skill',skill));
  const reproduction = await submitReproduction({controller,candidateRef,planRef:specimenRef,
    session:{targetRef,profileRef,mapRef,adapterRef,policyRef,improverRefs},
    bridge:{submit:async intent => ({...intent.request,arguments_used:intent.request,
      adapter_version:intent.adapter_version,status:'completed',job_id:'job-1'})},
    reportReader:async () => ({reproductionRef:proof}),
  });
  assert.equal(reproduction.status,'opened');
  const host = {
    proposer:{url:'https://proposer.example.test/v1/chat/completions',model:'fixture-proposer',max_output_tokens:32},
    critic:{url:'https://critic.example.test/v1/chat/completions',model:'fixture-critic',max_output_tokens:32},
    build:{source_checkout:join(directory,'source'),source_revision:'a'.repeat(40),
      build_image:'sha256:' + 'b'.repeat(64),docker_socket:join(directory,'docker.sock'),
      docker_data_root:join(directory,'private-docker'),runtime_oci_layout:join(directory,'oci'),
      runtime_manifest_digest:'sha256:' + 'c'.repeat(64),target_arch:'arm64',timeout_s:120},
  };
  const approval = {reproduction_key:reproduction.key,mutable_paths:[mutable],deadline,
    max_attempts:3,attempt_cost:attemptCost,session_cost:sessionCost,host};
  const plan = {...approval,schema:'software-factory-rsi/m2-iteration-plan/1',authority:'private_development_screening',
    opportunity_ref:reproduction.opportunity_ref,parent_ref:targetRef,profile_ref:profileRef,environment_ref:environmentRef,
    reproduction_ref:proof,budget_ref:budgetRef,map_ref:mapRef,policy_ref:policyRef,adapter_ref:adapterRef,base_revision:revision};
  return {controller,open,put,plan,approval,publishMap,reviewedTarget,config,setNow:value => {now = Date.parse(value);}};
}
