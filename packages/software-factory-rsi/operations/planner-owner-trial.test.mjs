import test from 'node:test';
import assert from 'node:assert/strict';
import {mkdtempSync,readFileSync,rmSync} from 'node:fs';
import {tmpdir} from 'node:os';
import {join} from 'node:path';
import childProcess from 'node:child_process';
import {syncBuiltinESMExports} from 'node:module';
import {Store} from '../rsi/store/index.js';
import {Controller} from '../rsi/core/index.js';
import {loadProfile} from '../rsi/profiles/index.js';
import {grantAllowance} from './set_allowance.mjs';
import {dispatchCapabilityStrategy} from './capability-strategy.mjs';
import {createRecord,digest} from '../rsi/records/index.js';
import {artifact} from '../integrations/m2/assess.js';
import {verifyProposal} from '../integrations/m2/planner-proposal.mjs';
import {trialPlannerOwnerRequest} from './planner-admission.mjs';

const compiler='jiuwenswarm/factory/plan_compile.py';
const source='def ceiling(old, value):\n    return value\n';
const replacement='    return min(old, value)';
const patch=['diff --git a/'+compiler+' b/'+compiler,'--- a/'+compiler,'+++ b/'+compiler,
  '@@ -1,2 +1,2 @@',' def ceiling(old, value):','-    return value','+'+replacement,''].join('\n');

function setup(t,{unmetered=false,edit=patch}={}) {
  const dir=mkdtempSync(join(tmpdir(),'rsi-test-planner-'));
  const store=new Store(dir),factoryId='local';
  const c={store,factoryId,now:Date.now};
  t.after(()=>{store.close();rmSync(dir,{recursive:true,force:true});});
  store.appendEvent('workspace_config',{factoryId});
  const run_id='defect',case_id=digest('case'),revision='a'.repeat(40),report_sha256=digest('report');
  const evidence_ref=artifact(c,'rsi_engine_observation',{native_factory_run_id:run_id,report_sha256});
  const request_ref=artifact(c,'rsi_capability_requested',{case_id,evidence_ref,report_sha256,action:'planner_change'},[evidence_ref]);
  const correction={result_id:'fixed'},identity={correction,head:[0,'builtin'],
    cases:[{run:run_id,plan_record:'plan'},{run:'control',plan_record:'other'}]};
  const evidence=[{id:'correction/fixed'},{id:compiler+'#L2',revision,sha256:digest(source)}];
  const diagnosis={owner:'planner',finding:'Global setting weakens the step limit.',citations:evidence.map(row=>row.id)};
  const receipt=resultRef=>store.appendEvent('model_invocation_receipt',{outcome:'completed',resultRef});
  const refs=['run','repo','lead'].map(role=>{
    const ref=artifact(c,'component_investigation_input',{run_id,role,evidence});
    const result=artifact(c,'component_investigation_result',role==='lead'?diagnosis:{finding:role},[ref]);
    receipt(result);
    return result;
  });
  const finding_ref=artifact(c,'scheduler_component_diagnosis',{diagnosis,run_id,revision,
    plan_record_sha256:'plan',correction_id:correction.result_id},refs);
  const owner={planner_trial:true,finding_ref,settings:{defect:{run_id},control:{run_id:'control'},
    component_sources:{[run_id]:{run_id,revision,files:{[compiler]:digest(source)}}},
    limits:{timeout_ms:60000,context_bytes:200000,per_case:1},python:'replay-fixture'}};
  const commands=[];
  // Stub just the Python/TLC boundary. Use real Git patching, journal and proposal verifier.
  const exec=childProcess.execFile;
  t.mock.method(childProcess,'execFile',(file,args,options,callback)=>{
    if (file!=='replay-fixture') return exec(file,args,options,callback);
    const command=args.at(-1);
    commands.push(command);
    return {stdin:{on(){},end(bytes){
      const packet=JSON.parse(bytes);
      if (command==='preview') return callback(null,JSON.stringify({identity,source,status:'reproduced',inputs:{}}));
      assert.equal(command,'trial');
      const text=readFileSync(packet.source,'utf8');
      assert.equal(text,source.replace('    return value',replacement));
      const candidate_sha256=digest(text);
      const proof={...packet,identity,candidate_sha256,trial_only:true};
      assert.throws(()=>verifyProposal(store,{...proof,trial_only:false}),/authority differ/);
      assert.throws(()=>verifyProposal(store,{...proof,candidate_sha256:digest(source)}),/Proposal differs/);
      const proposal=verifyProposal(store,proof);
      callback(null,JSON.stringify({status:'verified',identity,proposal,candidate_sha256}));
    }}};
  });
  syncBuiltinESMExports();
  t.after(()=>{t.mock.restoreAll();syncBuiltinESMExports();});
  const proposalText=JSON.stringify({hypothesis:'Keep all limits',prediction:'Use the tighter bound',
    disproved_if:'A prior bound is loosened',patch:edit});
  const model=async ({input,role})=>{
    assert.equal(JSON.parse(input).source,source);
    const text=proposalText;
    const inputRef=artifact(c,'rsi_trial_model_input',{role,input_sha256:digest(input)},[request_ref,finding_ref]);
    const result_ref=store.put(createRecord({kind:'artifact',factory_id:factoryId,visibility:'restricted',
      payload:{artifact_type:'rsi_trial_model_output',content:{role,text}},refs:[request_ref,finding_ref,inputRef]}));
    if (!unmetered) receipt(result_ref);
    return {text,result_ref};
  };
  const dispatch=()=>trialPlannerOwnerRequest(c,owner,{run_id,case_id,request_ref,authorized:()=>true,model});
  return {owner,dispatch,store,commands,proposalText,factoryId,run_id,case_id,report_sha256,evidence_ref};
}

test('dispatch through the trial author accounts for one offline provider reply and reuses its result',async t=>{
  const {owner,store,commands,proposalText,factoryId,run_id,case_id,report_sha256,evidence_ref}=setup(t);
  const c=new Controller({store,factoryId,profile:loadProfile()});
  grantAllowance(c,{tokens:300000,days:1,expected:null},{startDiagnosis:true});
  const proposal={strategy:{action:'planner_change',rationale:'Correct a limit',validation:'Preserve other graphs'}};
  const ref=artifact(c,'rsi_diagnosis_advisory',{improvement:proposal},[evidence_ref]);
  const event={factory_id:factoryId,case_id,run_id:'engine',native_factory_run_id:run_id,report_sha256,
    proposal,ref,evidence_ref};
  const enrollment={factory_id:factoryId,case_id,allowed_actions:['planner_change'],
    capabilities:{component:{planner:owner}}};
  const model=async ({input,onProviderIntent,onProviderUsage})=>{
    const body=JSON.parse(input);
    assert.equal(body.role,'planner_change');
    assert.match(body.instruction,/correct/);
    const wire_id=digest('offline provider').slice(0,32);
    const usage={input_tokens:125,cached_input_tokens:0,output_tokens:45};
    onProviderIntent(1,wire_id);
    onProviderUsage(1,usage,{wire_id,outcome:'completed'});
    return {text:proposalText,usage};
  };
  const dispatch=()=>dispatchCapabilityStrategy(c,event,{enrollment,authorized:()=>true,model});
  const result=await dispatch();
  assert.equal(result.status,'verified');
  assert.deepEqual(await dispatch(),result);
  assert.equal(c.refresh().budget.spent.tokens,170);
  assert.equal(store.events({type:'diagnosis_provider_receipt'}).length,1);
  assert.equal(store.events({type:'rsi_capability_result'}).length,1);
  assert.deepEqual(commands,['preview','trial']);
});

test('Planner trial binds a single private edit to the case and cannot authorize activation',async t=>{
  const {dispatch,store,commands}=setup(t);
  const result=await dispatch();
  assert.equal(result.status,'verified');
  assert.deepEqual(await dispatch(),result);
  assert.deepEqual(commands,['preview','trial']);
  const receipt=store.resolve(result.owner_result);
  assert.equal(store.resolve(receipt.refs[0]).visibility,'restricted');
  assert.equal(store.events({type:'planner_factory_activation'}).length,0);
});

test('mismatched source and missing proposal receipt stop before comparison',async t=>{
  const {dispatch,owner,store,commands}=setup(t,{unmetered:true});
  const binding=owner.settings.component_sources.defect;
  binding.revision='b'.repeat(40);
  await assert.rejects(dispatch(),/Missing cited/);
  assert.equal(store.events({type:'planner_trial_reserved'}).length,0);
  binding.revision='a'.repeat(40);
  await assert.rejects(dispatch(),/Missing completed model receipt/);
  assert.equal((await dispatch()).status,'pending');
  assert.deepEqual(commands,['preview','preview']);
});

test('the proposal cannot edit another component',async t=>{
  const {dispatch,store,commands}=setup(t,{edit:patch.replaceAll(compiler,'other.py')});
  await assert.rejects(dispatch(),/approved existing files/);
  assert.deepEqual(commands,['preview']);
  assert.equal(store.events({type:'planner_change_proposed'}).length,0);
});
