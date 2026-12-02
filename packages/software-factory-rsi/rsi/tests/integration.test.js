import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync,rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { generateKeyPairSync,sign } from 'node:crypto';
import { Store } from '../store/index.js';
import { Controller } from '../core/index.js';
import { createRecord } from '../records/index.js';
import { createAttestationVerifier,attestationBytes } from '../lab/trust.js';

// These are handwritten history, evidence and external receipt records. No
// factory, lab, hidden evaluator, or remote service is implemented or executed.
const profile={autonomy:{a2_needs_sound_diagnoses:3,a3_needs_clean_admissions:3,a4_needs_clean_promotions:3},critic:{max_repairs:2},component_qualification:{max_no_progress:3},improver:{min_closed_opportunities:10,min_recurring_sessions:5},factory_confirmation:{min_fresh_tasks:3}};
const time=Date.parse('2026-11-17T12:00:00Z');
const cost={spark_time_h:0,tokens:1,model_calls:0,hidden_loop_queries:0};
const zero={spark_time_h:0,tokens:0,model_calls:0,hidden_loop_queries:0};
function setup(t,{effect='pure'}={}) {
  const dir=mkdtempSync(join(tmpdir(),'rsi-integrated-'));
  let store=new Store(dir),controller;
  t.after(()=>{try{store.close();}catch{}rmSync(dir,{recursive:true,force:true});});
  const {publicKey,privateKey}=generateKeyPairSync('ed25519');
  const verifier=()=>createAttestationVerifier({publicKeys:{custodian:publicKey},replayStore:store.replayStore(),maxAgeMs:60000,clockSkewMs:0,now:()=>time});
  const makeController=boundary=>new Controller({store,profile,factoryId:'factory',now:()=>time,boundary:boundary??verifier()});
  controller=makeController();
  const put=(id,kind,payload,role='controller')=>store.put(createRecord({id,kind,payload,factory_id:'factory',producer:{role,skills:[],models:[]}}));
  controller.setBudget({id:'human-budget',expires_at:'2099-01-01T00:00:00Z',spark_time_h:100,tokens:1000,model_calls:100,hidden_loop_queries:{per_session:10,lifetime:100},concurrent_sessions:3,improver_share:0.2,autonomy_level_ceiling:'A4'},{role:'human'});
  for(const operation of ['read_runs','create_child','request_qualification','admit_child','submit_factory_attempt','promote','roll_back']) controller.setReadiness(operation,'verified',{source:'handwritten boundary-check receipt'});
  const mapRef=put('map','factory_map_snapshot',{sources:[],findings:[],readiness:[],mapping:[],gaps:[]});
  controller.advanceAutonomy('A1',{mapRef});
  const requestRef=put('historical-request','artifact',{artifact_type:'request',content:'historical frozen request'});
  for(let i=0;i<profile.autonomy.a2_needs_sound_diagnoses;i++) {
    const opportunityRef=put(`opportunity/${i}`,'opportunity',{symptom:'cross-run symptom',runs:['one','two','three'],tasks:['alpha','beta'],trigger:'rsi_selected'});
    const evidenceRef=put(`historical-evidence/${i}`,'evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{},diagnosis_ref:opportunityRef,attribution_overturned:false},'lab');
    controller.recordSoundDiagnosis(opportunityRef,evidenceRef);
  }
  controller.advanceAutonomy('A2');
  const interfaceRef=put('interface','artifact',{artifact_type:'interface',content:'immutable interface'});
  const target={object_id:'object',scope:'factory',mutable_paths:['body'],may_change:['body'],protected_paths:['judge'],effect_class:effect,interface_ref:interfaceRef,judge_ids:['judge']};
  const targetRef=put('target/parent','target',target);
  const childRef=put('target/child','target',{...target,parent_ref:targetRef});
  const profileRef=put('target-profile','target_profile',{mandatory_tests:['mandatory'],objective:'quality',margins:{quality:0.1},guards:{correctness:1},splits:{visible:'visible',loop:'hidden-loop',final:'hidden-final',confirmation:'confirmation'},limits:{no_progress:3},scoring_extensions:'disabled',actor_identities:{proposer:'proposer-model',critic:'critic-model'}});
  const artifact=id=>put(id,'artifact',{artifact_type:id,content:'frozen version'});
  const session={id:'session',targetRef,profileRef,mapRef,policyRef:artifact('policy'),adapterRef:artifact('adapter'),improverRefs:[artifact('skill')]};
  const environmentRef=artifact('environment');
  const evidence=stage=>put(`evidence/${stage}`,'evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{},environment_ref:environmentRef,stage},'lab');
  const signed=(stage,evidenceRef,overrides={})=>{
    const q={stage,factory_id:'factory',session_id:session.id,child_ref:childRef,parent_ref:targetRef,profile_ref:profileRef,evidence_ref:evidenceRef,verdict:'QUALIFIED',signer_id:'custodian',issued_at:new Date(time-1000).toISOString(),expires_at:new Date(time+10000).toISOString(),nonce:`nonce/${stage}`,integrity_passed:true,mandatory_parent_tests_passed:true,guards_passed:true,run_size:'full',profiler_attached:false,...(stage==='factory_confirmation'?{fresh_task_ids:['fresh/one','fresh/two','fresh/three'],equal_budgets:true,hardened_verifier_passed:true}:{}),...overrides};
    return {...q,signature:sign(null,attestationBytes(q),privateKey).toString('base64')};
  };
  const begin=()=>{
    controller.startSession(session);
    controller.proposeChange(session.id,{objects:['object'],paths:['body/skill.md'],child_ref:childRef,hypothesis:'one reusable change',predictions:{affected:['visible'],preserves:['known behavior'],transfers_because:'general mechanism'},disproved_if:['guard fails'],proposer_id:'proposer-model'});
    controller.criticReview(session.id,{producer:{role:'critic',id:'critic-model'},verdict:'pass',deterministic_check:'pass',reject_class:null,evidence:[]});
    const livenessRef=put('evidence/liveness','evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{},child_ref:childRef,liveness_passed:true},'lab');
    controller.beginEvaluation(session.id,{livenessRef});
  };
  const receipt=(intent,extra={})=>({...intent.request,status:'completed',job_id:`job/${intent.key}`,adapter_version:intent.adapter_version,arguments_used:structuredClone(intent.request),cost:structuredClone(intent.cost),...extra});
  const dispatch=async(operation,key,extra={})=>controller.dispatch({idempotencyKey:key,sessionId:session.id,operation,inputs:[targetRef,childRef,profileRef],cost:operation==='roll_back'?zero:cost,deadline:'2099-01-01T00:00:00Z'},async intent=>receipt(intent,extra));
  const component=async()=>{begin();const e=evidence('component');controller.pinEvaluationEvidence(session.id,e);const q=signed('component',e);await controller.verifyQualification(session.id,q);await dispatch('admit_child','admit');await controller.admit(session.id,q);return q;};
  const seedA3=()=>{const history=structuredClone(controller.status());history.level='A3';history.track.A3={source:'HANDWRITTEN HISTORICAL AUTHORIZATION FIXTURE; no factory run',clean_admissions:3,rollback_exercised:true};store.appendEvent('controller_state',history);controller=makeController();};
  const reopen=boundary=>{store.close();store=new Store(dir);controller=makeController(boundary);return controller;};
  return {get c(){return controller;},get store(){return store;},session,targetRef,childRef,begin,signed,evidence,dispatch,component,seedA3,reopen,verifier,makeController};
}

test('real Store and Ed25519 reject a signed result for the wrong child and lower autonomy',async t=>{
  const x=setup(t);x.begin();const evidence=x.evidence('component');x.c.pinEvaluationEvidence('session',evidence);
  const wrong=x.signed('component',evidence,{child_ref:{id:'wrong-child',sha256:'b'.repeat(64)}});
  await assert.rejects(x.c.verifyQualification('session',wrong),{code:'REFEREE_INTEGRITY'});
  assert.equal(x.c.status().level,'A1');assert.equal(x.c.status().sessions.session.standing,null);
  assert.equal(x.store.events().filter(e=>e.type==='attestation_verified').length,0);
});
test('verified component qualification requires an external admission receipt, then enters sandbox; A2 cannot promote',async t=>{
  const x=setup(t);x.begin();const evidence=x.evidence('component');x.c.pinEvaluationEvidence('session',evidence);const q=x.signed('component',evidence);
  await x.c.verifyQualification('session',q);
  await assert.rejects(x.c.admit('session',q),{code:'STANDING_RECEIPT_REQUIRED'});
  assert.equal(x.c.status().sessions.session.standing,null);
  await x.dispatch('admit_child','admit');await x.c.admit('session',q);
  assert.equal(x.c.status().sessions.session.standing,'rsi_sandbox');
  assert.throws(()=>x.c.promote('session'),{code:'AUTONOMY_REQUIRED'});
  assert.equal(x.store.events().filter(e=>e.type==='attestation_verified').length,1);
});
test('handwritten A3 history authorizes paired confirmation, external promotion and watch rollback',async t=>{
  const x=setup(t);await x.component();x.seedA3();
  const e=x.evidence('factory_confirmation');x.c.pinEvaluationEvidence('session',e,'factory_confirmation');const q=x.signed('factory_confirmation',e);
  await x.c.confirm('session',q);
  assert.throws(()=>x.c.promote('session'),{code:'STANDING_RECEIPT_REQUIRED'});
  await x.dispatch('promote','promote');x.c.promote('session');
  assert.equal(x.c.status().sessions.session.standing,'live_plans');assert.equal(x.c.status().sessions.session.parentRetained,true);
  await x.dispatch('roll_back','watch-rollback');x.c.monitor('session',{guard_crossed:true});
  assert.equal(x.c.status().sessions.session.standing,'suspended');assert.equal(x.c.status().level,'A2');
  assert.deepEqual(x.c.status().sessions.session.rollback.parent_ref,x.targetRef);
  assert.ok(x.store.events().some(e=>e.type==='ledger'&&e.payload.outcome==='rolled_back'));
});
test('irreversible object cannot dispatch live promotion even with signed confirmation',async t=>{
  const x=setup(t,{effect:'irreversible'});await x.component();x.seedA3();const e=x.evidence('factory_confirmation');x.c.pinEvaluationEvidence('session',e,'factory_confirmation');await x.c.confirm('session',x.signed('factory_confirmation',e));
  await assert.rejects(x.dispatch('promote','forbidden-promotion'),{code:'IRREVERSIBLE_PROMOTION'});
  assert.throws(()=>x.c.promote('session'),{code:'IRREVERSIBLE_PROMOTION'});
  assert.equal(x.c.status().operations['forbidden-promotion'],undefined);
});
test('restart recovers only the identical pending verified signature; ordinary replay stays forbidden',async t=>{
  const x=setup(t);x.begin();const e=x.evidence('component');x.c.pinEvaluationEvidence('session',e);const q=x.signed('component',e);
  const boundary=x.verifier();
  const crashing=x.makeController({verifyAttestation:async(a,expected)=>{await boundary.verifyAttestation(a,expected);throw new Error('simulated crash after durable verification');},recoverAttestation:boundary.recoverAttestation});
  await assert.rejects(crashing.verifyQualification('session',q),/simulated crash/);
  const recovered=x.reopen();assert.ok(recovered.status().sessions.session.verificationPending.component);
  await recovered.verifyQualification('session',q);
  assert.equal(recovered.status().sessions.session.verificationPending.component,undefined);
  assert.equal(recovered.status().sessions.session.verifiedQualifications.component.qualification.signature,q.signature);
  await assert.rejects(x.verifier().verifyAttestation(q,q),{code:'REFEREE_INTEGRITY'});
  await x.dispatch('admit_child','admit-after-restart');await x.c.admit('session',q);
  assert.equal(x.c.status().sessions.session.standing,'rsi_sandbox');
});
