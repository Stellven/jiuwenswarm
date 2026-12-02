import test from 'node:test';
import assert from 'node:assert/strict';
import { generateKeyPairSync, sign } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { Controller } from '../core/index.js';
import { attestationBytes, createAttestationVerifier } from '../lab/trust.js';
import { createRecord, digest } from '../records/index.js';
import { loadSkills } from '../skills/index.js';
import { Store } from '../store/index.js';

const profile = {improver:{min_closed_opportunities:10,min_recurring_sessions:5,probation_sessions:5}};
const zero = {tokens:0,spark_time_h:0,model_calls:0,hidden_loop_queries:0};
const time = Date.parse('2026-11-18T15:00:00Z');
const iso = value => new Date(value).toISOString();
const campaignId = 'skill-campaign';

// The campaign and historical factory outcomes are fixtures. The SQLite
// journal and referee signature verifier are real. No adapter is contacted.
async function fixture(t) {
  const directory = mkdtempSync(join(tmpdir(),'rsi-skill-probation-'));
  let store = new Store(directory);
  let now = time;
  t.after(() => {store.close(); rmSync(directory,{recursive:true,force:true});});
  const {publicKey,privateKey} = generateKeyPairSync('ed25519');
  const verifier = () => createAttestationVerifier({publicKeys:{referee:publicKey},replayStore:store.replayStore(),
    maxAgeMs:60_000,clockSkewMs:0,now:() => now});
  const makeController = (boundary=verifier()) => new Controller({store,profile,factoryId:'factory',boundary,now:() => now});
  let controller = makeController();
  const reopen = wrapBoundary => {
    store.close();
    store = new Store(directory);
    controller = makeController(wrapBoundary?.(verifier()));
  };
  const put = (id,kind,payload,role='controller') => store.put(createRecord({id,kind,payload,factory_id:'factory',producer:{role,skills:[],models:[]}}));
  const artifact = (id,content=id,type='fixture') => put(id,'artifact',{artifact_type:type,content});
  const baseline = await loadSkills();
  const parent = baseline.find(s => s.name === 'diagnose');
  const newText = parent.text.replace('Version: 1','Version: 2') + '\nCheck the provenance of the cited memory entry.\n';
  const child = {name:parent.name,version:'2',text:newText,sha256:digest(newText)};
  const parentSkillRef = artifact('diagnose-v1',parent,'rsi_skill');
  const childSkillRef = artifact('diagnose-v2',child,'rsi_skill');
  const policyRef = artifact('policy');
  const adapterRef = artifact('adapter');
  const interfaceRef = artifact('interface');
  const requestRef = artifact('request');
  const mapRef = put('map','factory_map_snapshot',{sources:[],findings:[],readiness:[],mapping:[],gaps:[]});
  const profileRef = put('target-profile','target_profile',{mandatory_tests:['mandatory'],objective:'quality',
    margins:{quality:0.1},guards:{correctness:1},splits:{visible:'visible',loop:'hidden-loop',final:'hidden-final',confirmation:'confirmation'},
    limits:{no_progress:3},scoring_extensions:'disabled',actor_identities:{proposer:'proposer-model',critic:'critic-model'}});
  const paths = ['rsi/skills/diagnose.v2.md'];
  const target = {object_id:'diagnose-skill',scope:'improver',target_kind:'rsi_skill',skill_name:'diagnose',skill_ref:parentSkillRef,
    mutable_paths:paths,may_change:paths,protected_paths:['rsi/core','rsi/skills/critic.v1.md'],effect_class:'pure',interface_ref:interfaceRef};
  const targetRef = put('skill-parent','target',target);
  const childRef = put('skill-child','target',{...target,skill_ref:childSkillRef,parent_ref:targetRef});
  const factoryTarget = {object_id:'factory-component',scope:'factory',mutable_paths:['body'],may_change:['body'],
    protected_paths:['judge'],effect_class:'pure',interface_ref:interfaceRef};
  const factoryTargetRef = put('factory-component','target',factoryTarget);
  const oldTargetRef = put('older-factory-component','target',{...factoryTarget,object_id:'older-factory-component'});
  const factoryPins = {targetRef:factoryTargetRef,profileRef,mapRef,policyRef,adapterRef,improverRefs:[parentSkillRef]};

  controller.setBudget({id:'human-grant',expires_at:iso(now+60_000),spark_time_h:100,tokens:1000,model_calls:100,
    hidden_loop_queries:{per_session:2,lifetime:20},concurrent_sessions:4,improver_share:0.2,autonomy_level_ceiling:'A3'},{role:'human'});
  for (const operation of ['promote','roll_back']) controller.setReadiness(operation,'verified',{source:'handwritten fixture receipt'});
  function signed(evidenceRef,{guards=true,nonce=evidenceRef.id}={}) {
    const qualification = {stage:'factory_confirmation',factory_id:'factory',session_id:campaignId,child_ref:childRef,parent_ref:targetRef,
      profile_ref:profileRef,evidence_ref:evidenceRef,verdict:'QUALIFIED',signer_id:'referee',issued_at:iso(now-1000),expires_at:iso(now+10000),
      nonce,integrity_passed:true,guards_passed:guards};
    return {...qualification,signature:sign(null,attestationBytes(qualification),privateKey).toString('base64')};
  }
  function seed(update) {
    const history = structuredClone(controller.status());
    update(history);
    store.appendEvent('controller_state',history);
    controller = makeController();
  }
  function recordCohort(prefix,skillRef,{tokens,sparkTime,improvements,from}) {
    const cohort = [];
    for (let i=0;i<5;i++) {
      const id = `${prefix}-${i}`;
      const retained = i < improvements;
      const retainedRef = retained ? put(`${id}-child`,'target',{...factoryTarget,parent_ref:factoryTargetRef}) : null;
      cohort.push({...factoryPins,id,improverRefs:[skillRef],scope:'factory',status:retained?'QUALIFIED':'NO_IMPROVEMENT',
        closedAt:iso(from+i*100),standing:retained?'live_plans':null,watchCompleted:retained,
        confirmation:retained?{verdict:'QUALIFIED'}:null,change:retained?{child_ref:retainedRef}:null,
        spent:{...zero,tokens,spark_time_h:sparkTime}});
    }
    return cohort;
  }
  const baselineSessions = recordCohort('baseline',parentSkillRef,{tokens:20,sparkTime:2,improvements:2,from:now-6000});
  const confirmationRef = put('confirmation-evidence','evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{}},'referee');
  seed(history => {
    history.level = 'A3';
    history.track.A3 = {source:'handwritten eligibility fixture'};
    history.memoryProvenance = {rsi_skills:[parentSkillRef]};
    for (const session of [...baselineSessions].reverse()) history.sessions[session.id] = session;
    history.sessions[campaignId] = {...factoryPins,id:campaignId,targetRef,scope:'improver',status:'QUALIFIED',standing:'factory-confirmed',
      target,profile:store.resolve(profileRef).payload,spent:{...zero},change:{child_ref:childRef},confirmation:signed(confirmationRef)};
  });
  controller.startSession({...factoryPins,id:'old-open',targetRef:oldTargetRef});
  function dispatch(operation,cost=zero) {
    return controller.dispatch({idempotencyKey:operation,sessionId:campaignId,operation,inputs:[targetRef,childRef,profileRef],
      cost,deadline:iso(time+120_000)},async intent => ({...intent.request,adapter_version:intent.adapter_version,
      arguments_used:structuredClone(intent.request),status:'completed',job_id:`fixture/${operation}`,cost}));
  }
  async function promote() {
    await dispatch('promote');
    controller.promote(campaignId);
  }
  let probationSessions = [];
  function closeProbation({tokens=8,improvements=1}={}) {
    probationSessions = recordCohort('probation',childSkillRef,{tokens,sparkTime:1,improvements,from:time+1000});
    now = time+3000;
    seed(history => {
      for (const session of [...probationSessions].reverse()) history.sessions[session.id] = session;
    });
  }
  function proof({refId='probation-proof',role='referee',guards=true,baselineIds=baselineSessions.map(s => s.id),probationIds=probationSessions.map(s => s.id)}={}) {
    const evidenceRef = put(refId,'evidence_bundle',{request_ref:requestRef,runs:[],metrics:[],counts:{},child_ref:childRef,
      watch_completed:true,guards_passed:guards,regression:!guards,probation:{kind:'improver_probation',parent_skill_ref:parentSkillRef,
        child_skill_ref:childSkillRef,baseline_session_ids:baselineIds,probation_session_ids:probationIds}},role);
    return {evidenceRef,attestation:signed(evidenceRef,{guards})};
  }
  return {get c(){return controller;},get store(){return store;},baseline,parentSkillRef,childSkillRef,factoryPins,targetRef,
    reopen,dispatch,promote,closeProbation,proof,expireBudget:() => {now=time+61_000;}};
}

test('receipt-gated skill activation preserves prior session pins and watch requires a signed clean comparison',async t => {
  const x = await fixture(t);
  assert.throws(() => x.c.promote(campaignId),{code:'STANDING_RECEIPT_REQUIRED'});
  assert.equal(x.c.activeSkills(x.baseline).find(s => s.name === 'diagnose').version,'1');
  await x.promote();
  let state = x.c.status();
  assert.deepEqual(state.activeSkillRefs.diagnose,x.childSkillRef);
  assert.deepEqual(state.sessions['old-open'].improverRefs,[x.parentSkillRef]);
  assert.deepEqual(state.memoryProvenance.rsi_skills,[x.childSkillRef]);
  assert.equal(x.c.activeSkills(x.baseline).find(s => s.name === 'diagnose').version,'2');
  assert.throws(() => x.c.startSession({...x.factoryPins,id:'stale'}),{code:'STALE_SKILL_PIN'});
  assert.throws(() => x.c.startSession({...x.factoryPins,id:'duplicate',improverRefs:[x.parentSkillRef,x.childSkillRef]}),{code:'STALE_SKILL_PIN'});
  const newSession = x.c.startSession({...x.factoryPins,id:'current',improverRefs:[x.childSkillRef]});
  assert.deepEqual(newSession.improverRefs,[x.childSkillRef]);

  x.closeProbation();
  const proof = x.proof();
  assert.throws(() => x.c.completeWatch(campaignId,proof.evidenceRef),{code:'PROBATION_INCOMPLETE'});
  await assert.rejects(x.c.assessSkillProbation(campaignId,x.proof({refId:'self-assessment',role:'proposer'})),{code:'WATCH_EVIDENCE_REQUIRED'});
  const result = await x.c.assessSkillProbation(campaignId,proof);
  assert.equal(result.status,'complete');
  assert.equal(result.costs.baseline.tokens.value,50);
  assert.equal(result.costs.probation.tokens.value,40);
  x.c.completeWatch(campaignId,proof.evidenceRef);
  x.reopen();
  state = x.c.status();
  assert.equal(state.sessions[campaignId].watchCompleted,true);
  assert.deepEqual(state.sessions[campaignId].watchEvidence,proof.evidenceRef);
  assert.deepEqual(state.activeSkillRefs.diagnose,x.childSkillRef);
});

test('measured cost regression restores the parent atomically and the restart completes zero-cost rollback',async t => {
  const x = await fixture(t);
  await x.promote();
  x.closeProbation({tokens:20});
  const result = await x.c.assessSkillProbation(campaignId,x.proof());
  assert.equal(result.status,'regressed');
  assert.equal(result.costs.probation.tokens.value,100);
  const persisted = x.store.events().filter(e => e.type === 'controller_state').at(-1).payload;
  assert.deepEqual(persisted.activeSkillRefs.diagnose,x.parentSkillRef);
  assert.deepEqual(persisted.memoryProvenance.rsi_skills,[x.parentSkillRef]);
  assert.equal(persisted.sessions[campaignId].standing,'rollback_pending');
  assert.equal(persisted.level,'A2');
  x.reopen();
  assert.deepEqual(x.c.status().sessions[campaignId].rollback.parent_ref,x.targetRef);
  assert.equal(x.c.status().sessions[campaignId].rollback.pending,true);
  assert.deepEqual(x.c.status().sessions['probation-0'].improverRefs,[x.childSkillRef]);
  x.expireBudget();
  await assert.rejects(x.dispatch('roll_back',{...zero,tokens:1}),{code:'ROLLBACK_COST_UNCOVERED'});
  await x.dispatch('roll_back');
  x.c.rollback(campaignId,'skill probation cost regression');
  assert.equal(x.c.status().sessions[campaignId].standing,'suspended');
  assert.equal(x.c.status().sessions[campaignId].rollback.pending,false);
  assert.deepEqual(x.c.status().activeSkillRefs.diagnose,x.parentSkillRef);
});

test('signed results with zero retained confirmations leave the probation open',async t => {
  const x = await fixture(t);
  await x.promote();
  assert.throws(()=>x.c.monitor(campaignId,{worse_cost_per_improvement:true}),{code:'SIGNED_PROBATION_REQUIRED'});
  x.closeProbation({improvements:0});
  const proof = x.proof();
  const result = await x.c.assessSkillProbation(campaignId,proof);
  assert.equal(result.status,'pending');
  assert.deepEqual(result.costs.probation.tokens,{status:'unavailable',value:null,numerator:40,denominator:0});
  assert.throws(() => x.c.completeWatch(campaignId,proof.evidenceRef),{code:'PROBATION_INCOMPLETE'});
  x.reopen();
  assert.equal(x.c.status().sessions[campaignId].standing,'live_plans');
  assert.equal(x.c.status().sessions[campaignId].watchCompleted,undefined);
});

test('probation restarts only the identical signature after durable referee verification',async t => {
  const x = await fixture(t);
  await x.promote();
  x.closeProbation();
  const proof = x.proof();
  x.reopen(boundary => ({...boundary,async verifyAttestation(...args) {
    await boundary.verifyAttestation(...args);
    throw new Error('simulated interruption after referee verification');
  }}));
  await assert.rejects(x.c.assessSkillProbation(campaignId,proof),/simulated interruption/);
  x.reopen();
  assert.deepEqual(x.c.status().sessions[campaignId].probationVerificationPending.evidenceRef,proof.evidenceRef);
  await assert.rejects(x.c.assessSkillProbation(campaignId,x.proof({refId:'different-proof'})),{code:'VERIFICATION_CONFLICT'});
  assert.equal((await x.c.assessSkillProbation(campaignId,proof)).status,'complete');
  assert.equal(x.c.status().sessions[campaignId].probationVerificationPending,undefined);
  assert.equal(x.store.events().filter(e => e.type === 'attestation_verified').length,1);
});

test('probation resumes an exact pending proof interrupted before nonce reservation',async t => {
  const x=await fixture(t);
  await x.promote();x.closeProbation();const proof=x.proof();
  x.reopen(boundary=>({...boundary,async verifyAttestation(){throw new Error('interrupted before reservation');}}));
  await assert.rejects(x.c.assessSkillProbation(campaignId,proof),/before reservation/);
  assert.equal(x.store.events().filter(e=>e.type==='attestation_verified').length,0);
  x.reopen();
  assert.equal((await x.c.assessSkillProbation(campaignId,proof)).status,'complete');
  assert.equal(x.store.events().filter(e=>e.type==='attestation_verified').length,1);
});
