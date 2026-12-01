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

const profile = {
  autonomy: { a2_needs_sound_diagnoses: 1 },
  improver: { min_closed_opportunities: 1, min_recurring_sessions: 1 }
};

async function setup(t, targetKind = 'cc') {
  const directory = mkdtempSync(join(tmpdir(), 'rsi-memory-controller-'));
  let store = new Store(directory);
  t.after(() => {
    store.close();
    rmSync(directory, { recursive: true, force: true });
  });
  const time = Date.parse('2026-11-18T12:00:00Z');
  const now = () => time;
  const { publicKey, privateKey } = generateKeyPairSync('ed25519');
  const verifier = () => createAttestationVerifier({
    publicKeys: { custodian: publicKey }, replayStore: store.replayStore(), maxAgeMs: 60000, clockSkewMs: 0, now
  });
  const makeController = (boundary = verifier()) => new Controller({ store, profile, factoryId: 'factory', now, boundary });
  let controller = makeController();
  const put = (id, kind, payload, role = 'controller') => store.put(createRecord({
    id, kind, payload, factory_id: 'factory', producer: { role, skills: [], models: [] }
  }));
  const artifact = (id, content = id) => put(id, 'artifact', { artifact_type: id, content });
  const mapRef = put('map', 'factory_map_snapshot', { sources: [], findings: [], readiness: [], mapping: [], gaps: [] });
  const target = {
    object_id: 'object', target_kind: targetKind, scope: 'factory', interface_ref: artifact('interface'),
    mutable_paths: ['body'], protected_paths: ['judge'], may_change: ['body'], effect_class: 'pure'
  };
  const targetRef = put('target/parent', 'target', target);
  const childRef = put('target/child', 'target', { ...target, parent_ref: targetRef });
  const profileRef = put('target-profile', 'target_profile', {
    mandatory_tests: ['mandatory'], objective: 'quality', margins: { quality: 0.1 }, guards: { correctness: 1 },
    splits: { development: 'visible', loop: 'hidden-loop', final: 'hidden-final', confirmation: 'confirmation' },
    limits: { no_progress: 3 }, scoring_extensions: 'disabled', actor_identities: { proposer: 'proposer-model', critic: 'critic-model' }
  });
  const policyRef = artifact('policy');
  const skill = (await loadSkills()).find(item => item.name === 'diagnose');
  const skillRef = put('skill/diagnose/v1', 'artifact', { artifact_type: 'rsi_skill', content: skill });
  const provenance = {
    cc: 'cc@1', verifier: 'verifier@1', planner: 'planner@1', rsi_skills: [skillRef], rsi_code: 'rsi@1',
    policy_version: policyRef, model: 'model@1', machine: 'fixture-machine'
  };
  const opportunityRef = put('opportunity/visible', 'opportunity', {
    id: 'observed/opportunity', target_ref: targetRef, symptom: 'Repeated visible failure',
    runs: ['one', 'two', 'three'], tasks: ['alpha', 'beta'], trigger: 'rsi_selected'
  });
  const requestRef = artifact('frozen-request');
  const evidence = (name, extra = {}) => put(`evidence/${name}`, 'evidence_bundle', {
    request_ref: requestRef, runs: [], metrics: [], counts: { A: 2, B: 3 }, ...extra
  }, 'lab');

  controller.setBudget({
    id: 'human-budget', expires_at: '2099-01-01T00:00:00Z', spark_time_h: 10, tokens: 100, model_calls: 10,
    hidden_loop_queries: { per_session: 3, lifetime: 10 }, concurrent_sessions: 2, improver_share: 0.2, autonomy_level_ceiling: 'A2'
  }, { role: 'human' });
  for (const operation of ['read_runs', 'create_child', 'request_qualification', 'admit_child']) {
    controller.setReadiness(operation, 'verified', { source: 'Fixture operation proof' });
  }
  controller.advanceAutonomy('A1', { mapRef });
  controller.recordSoundDiagnosis(opportunityRef, evidence('diagnosis', { diagnosis_ref: opportunityRef, attribution_overturned: false }));
  controller.advanceAutonomy('A2');
  controller.setMemoryProvenance(provenance, { object: targetRef });
  const memoryEntryId = controller.recordMemoryDiagnosis(opportunityRef, {
    attribution: 'implementation', mechanism: 'The skill omitted the evidence check', authorized_component: targetRef
  });
  const session = { id: 'session', targetRef, profileRef, mapRef, policyRef, adapterRef: artifact('adapter'), improverRefs: [skillRef], opportunityRef, memoryEntryId };
  const start = () => {
    controller.startSession(session);
    controller.proposeChange(session.id, {
      objects: ['object'], paths: ['body/skill.md'], child_ref: childRef, proposer_id: 'proposer-model',
      hypothesis: 'Check the visible evidence', predictions: { will_fix: ['Repeated visible failure'], must_not_break: ['Existing behavior'] },
      disproved_if: ['No change in the named failure']
    });
    controller.criticReview(session.id, { producer: { role: 'critic', id: 'critic-model' }, verdict: 'pass', deterministic_check: 'pass' });
    const livenessRef = evidence('liveness', { child_ref: childRef, liveness_passed: true });
    controller.beginEvaluation(session.id, { livenessRef });
  };
  const pinResult = () => {
    const evidenceRef = evidence('component', { child_ref: childRef });
    controller.pinEvaluationEvidence(session.id, evidenceRef);
    const attemptId = controller.status().sessions[session.id].memoryAttemptId;
    const unsigned = {
      stage: 'component', factory_id: 'factory', session_id: session.id, child_ref: childRef, parent_ref: targetRef,
      profile_ref: profileRef, evidence_ref: evidenceRef, verdict: 'QUALIFIED', signer_id: 'custodian', nonce: 'memory-evaluation',
      issued_at: new Date(time).toISOString(), expires_at: new Date(time + 10000).toISOString(), integrity_passed: true,
      mandatory_parent_tests_passed: true, guards_passed: true, run_size: 'full', profiler_attached: false,
      memory_cause_id: memoryEntryId, memory_attempt_id: attemptId, memory_cause_consistent: true,
      memory_outcome: { fixed: 1, missed: 0, unpredicted_regressions: 0 },
      memory_skill_attribution: { skill_ref: skillRef, skill_name: skill.name, symptom: 'Evidence check missed' }
    };
    return { ...unsigned, signature: sign(null, attestationBytes(unsigned), privateKey).toString('base64') };
  };
  const reopen = () => {
    store.close();
    store = new Store(directory);
    controller = makeController();
  };
  const admit = async qualification => {
    await controller.dispatch({
      idempotencyKey: 'admit-memory-child', sessionId: session.id, operation: 'admit_child', inputs: [targetRef, childRef, profileRef],
      cost: { spark_time_h: 0, tokens: 0, model_calls: 0, hidden_loop_queries: 0 }, deadline: '2099-01-01T00:00:00Z'
    }, async intent => ({
      ...intent.request, status: 'completed', job_id: 'fixture/admit', adapter_version: intent.adapter_version,
      arguments_used: intent.request, cost: intent.cost
    }));
    await controller.admit(session.id, qualification);
  };
  return {
    get controller() { return controller; }, get store() { return store; }, session, skill, skillRef, provenance, targetRef,
    start, pinResult, verifier, reopen, makeController, admit
  };
}

for (const kind of ['planner', 'workflow']) {
  test(`reopening a ${kind} target preserves its reference and identifies its memory as planner`, async t => {
    const fixture = await setup(t, kind);
    fixture.reopen();
    assert.equal(fixture.store.resolve(fixture.targetRef).payload.target_kind, kind);
    const [entry] = fixture.controller.readMemory('proposer');
    assert.deepEqual(entry.target, {kind: 'planner', name: 'object'});
  });
}

test('controller links a signed aggregate outcome and skill attribution exactly once across restart', async t => {
  const x = await setup(t);
  x.start();
  const q = x.pinResult();
  const [before] = x.controller.readMemory();
  assert.equal(before.status, 'hypothesis');
  assert.deepEqual(before.attempts[0].prediction.willFix, ['Repeated visible failure']);
  assert.deepEqual(before.attempts[0].outcomes, []);
  await x.controller.verifyQualification(x.session.id, q);
  x.reopen();
  await x.controller.verifyQualification(x.session.id, q);
  await x.admit(q);
  const [entry] = x.controller.readMemory('proposer');
  assert.equal(entry.status, 'referee_confirmed');
  const [attempt] = entry.attempts;
  assert.equal(attempt.outcomes.length, 1);
  assert.equal(attempt.outcomes[0].fixed, 1);
  assert.equal(attempt.outcomes[0].qualificationDigest, digest(q));
  const rows = x.store.events().filter(event => event.type === 'ledger' && event.payload.outcome === 'memory_evidence');
  assert.equal(rows.length, 1);
  const [row] = rows;
  assert.equal(row.payload.memory_entry_id, entry.id);
  assert.equal(row.payload.memory_attempt_id, attempt.id);
  assert.equal(row.payload.skill_name, x.skill.name);
  assert.deepEqual(row.payload.skill_ref, x.skillRef);
  assert.equal(row.payload.qualification_digest, attempt.outcomes[0].qualificationDigest);
  assert(attempt.lifecycle.some(item => item.ledgerEventId === row.id));
  const campaign = x.controller.skillCampaign([x.skill]);
  assert.equal(campaign.status, 'open');
  assert.equal(campaign.memory_entry_id, entry.id);
  assert.deepEqual(campaign.evidence_sessions, [x.session.id]);
  assert.equal(x.store.events().filter(event => event.type === 'attestation_verified').length, 1);
  await assert.rejects(x.verifier().verifyAttestation(q, q), { code: 'REFEREE_INTEGRITY' });
  for (const role of ['lab', 'referee', 'custodian']) {
    assert.throws(() => x.controller.readMemory(role), { code: 'MEMORY_READ_FORBIDDEN' });
  }
});

test('a session retains its attempt provenance after a version changes during evaluation and signature recovery', async t => {
  const x = await setup(t);
  x.start();
  const q = x.pinResult();
  const boundary = x.verifier();
  const crashing = x.makeController({
    verifyAttestation: async (attestation, expected) => {
      await boundary.verifyAttestation(attestation, expected);
      throw new Error('Simulated crash after durable signature reservation');
    },
    recoverAttestation: boundary.recoverAttestation
  });
  await assert.rejects(crashing.verifyQualification(x.session.id, q), /Simulated crash/);
  x.reopen();
  x.controller.setMemoryProvenance({ ...x.provenance, verifier: 'verifier@2' }, { object: x.targetRef });
  await x.controller.verifyQualification(x.session.id, q);
  const [entry] = x.controller.readMemory();
  assert.equal(entry.status, 'advisory');
  assert.equal(entry.attempts[0].outcomes[0].provenance.verifier, 'verifier@1');
  assert.equal(x.controller.status().sessions[x.session.id].verificationPending.component, undefined);
  x.controller.setMemoryProvenance(x.provenance);
  assert.equal(x.controller.readMemory()[0].status, 'advisory');
  x.controller.setMemoryProvenance(x.provenance, { object: x.targetRef });
  assert.equal(x.controller.readMemory()[0].status, 'referee_confirmed');
});

test('session input cannot seed verification state and a tampered outcome stays out of memory', async t => {
  const x = await setup(t);
  assert.throws(() => x.controller.startSession({ ...x.session, verifiedQualifications: {} }), { code: 'UNTRUSTED_SESSION_STATE' });
  assert.equal(x.controller.status().sessions[x.session.id], undefined);
  x.start();
  const q = x.pinResult();
  await assert.rejects(x.controller.verifyQualification(x.session.id, {
    ...q, memory_outcome: { fixed: 999 }
  }), { code: 'REFEREE_INTEGRITY' });
  const [entry] = x.controller.readMemory();
  assert.equal(entry.status, 'hypothesis');
  assert.deepEqual(entry.attempts[0].outcomes, []);
  assert.equal(x.store.events().filter(event => event.type === 'attestation_verified').length, 0);
});
