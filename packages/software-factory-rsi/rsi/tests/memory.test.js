import assert from 'node:assert/strict';
import { generateKeyPairSync, sign, verify } from 'node:crypto';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { attestationBytes, createAttestationVerifier } from '../lab/trust.js';
import { createMemory } from '../memory/index.js';
import { canonicalJSON, createRecord } from '../records/index.js';
import { Store } from '../store/index.js';

const target = { kind: 'cc', name: 'scheduler' };
const provenance = { cc: 'scheduler@1', verifier: 'verifier@1', planner: 'planner@1',
  library_workflow: 'library@1', rsi_skills: 'skills@1', rsi_code: 'code@1', policy_version: 'policy@1',
  model: 'model@1', machine: 'machine@1', telemetry_window: { from: '2026-11-17T00:00:00Z', to: '2026-11-18T00:00:00Z' } };
const origin = Date.parse('2026-11-18T12:00:00Z');
const code = (fn, expected) => assert.throws(fn, error => error.code === expected);

function fixture(t, options = {}) {
  const path = mkdtempSync(join(tmpdir(), 'rsi-memory-'));
  let store = new Store(path);
  let time = origin;
  const now = () => time;
  const memory = () => createMemory({ store, factoryId: 'factory', now, ...options });
  const write = fn => store.transaction(fn);
  const put = (id, kind, payload, fields = {}) =>
    store.put(createRecord({ id, kind, factory_id: 'factory', payload, created_at: new Date(now()).toISOString(), ...fields }));
  const opportunity = (id, fields) => put(id, 'opportunity', { symptom: 'Recurring queue timeout', runs: [], tasks: [], trigger: 'rsi_selected' }, fields);
  const child = id => put(id, 'target', { object_id: target.name, scope: 'factory', mutable_paths: [], protected_paths: [], effect_class: 'pure' });
  const evidence = (id, childRef, role = 'lab') => put(id, 'evidence_bundle', {
    request_ref: childRef, child_ref: childRef, runs: [{ hidden_id: 'private-run' }], metrics: [], counts: { A: 6, B: 8 },
    diagnostics: { hidden_input: 'private-prompt' }
  }, { visibility: 'restricted', producer: { role, id: 'independent-runner', skills: [], models: [] } });
  const start = ({ id, rootCause, opportunityRef, causeClass = 'implementation' } = {}) =>
    write(() => memory().openCause({ id, causeClass, target, rootCause: rootCause ?? 'Queue attempts ignore backpressure', opportunityRef: opportunityRef ?? opportunity('opp/one'), provenance }));
  const prediction = { willFix: ['queue_timeout'], mustNotBreak: ['prompt bypasses queue when idle'] };
  const register = (causeId, fields = {}) => write(() => memory().registerAttempt({ causeId, childRef: child('child/one'),
    sessionId: 'session/one', change: 'Bound requests in flight', rationale: 'Prevent queue starvation', prediction, provenance, ...fields }));
  const read = (options = {}) => memory().read({ role: 'critic', currentProvenance: provenance, ...options });
  t.after(() => { store.close(); rmSync(path, { recursive: true, force: true }); });
  return { get store() { return store; }, reopen() { store.close(); store = new Store(path); }, memory, write, start, register, read, put, child, opportunity, evidence, now, advance(ms) { time += ms; } };
}

test('keeps rejected and later attempts in order across restart without synthesizing historical outcomes', t => {
  const f = fixture(t);
  const causeId = f.start();
  const failed = f.register(causeId);
  const childRef = f.child('child/one');
  f.write(() => {
    const ledgerEventId = f.store.appendEvent('ledger', { factory_id: 'factory', session_id: 'session/one',
      change: { child_ref: childRef }, outcome: 'critic_rejected', reason: 'test_hardcoding',
      recorded_at: new Date(f.now()).toISOString(), fixed: 500 });
    f.memory().recordLedger(failed, ledgerEventId, { reached: 'critic_review' });
    f.memory().recordLedger(failed, ledgerEventId, { reached: 'critic_review' });
  });
  code(() => f.write(() => f.memory().beginAttempt(failed)), 'MEMORY_PREDICTION_LATE');
  const next = f.register(causeId, { childRef: f.child('child/two'), change: 'Bound requests by capacity' });
  f.write(() => f.memory().beginAttempt(next));
  f.reopen();
  const [entry] = f.read({ causeClass: 'implementation', targetKind: 'cc', targetName: 'scheduler' });
  assert.equal(entry.status, 'hypothesis');
  assert.deepEqual(entry.attempts.map(attempt => attempt.id), [failed, next]);
  assert.equal(entry.attempts[0].lifecycle[0].result, 'critic_rejected');
  assert.equal(entry.attempts[0].lifecycle[0].reason, 'test_hardcoding');
  assert.equal(entry.attempts[0].lifecycle.length, 1);
  assert.deepEqual(entry.attempts[0].outcomes, []);
  assert.deepEqual(entry.attempts[1].prediction.willFix, ['queue_timeout']);
  assert.equal(entry.attempts[1].startedAt, new Date(origin).toISOString());
  assert.throws(() => entry.attempts[0].prediction.willFix.push('override'), TypeError);
});

test('rejects historical predictions and only permits revisiting a tried mechanism with new grounds', t => {
  const f = fixture(t);
  const causeId = f.start();
  const childRef = f.child('child/historical');
  f.write(() => f.store.appendEvent('operation_intent', { factory_id: 'factory', sessionId: 'session/historical',
    operation: 'submit_lab_experiment', request: { child_ref: childRef } }));
  code(() => f.register(causeId, { childRef, sessionId: 'session/historical' }), 'MEMORY_PREDICTION_LATE');
  code(() => f.register(causeId, { prediction: { willFix: ['queue_timeout'], mustNotBreak: [], registeredAt: '2025-09-01T00:00:00Z' } }), 'INVALID_MEMORY_PREDICTION');
  const attemptId = f.register(causeId);
  f.write(() => f.memory().beginAttempt(attemptId));
  code(() => f.register(causeId), 'MEMORY_PREDICTION_LATE');
  const revisit = { childRef: f.child('child/revisit'), sessionId: 'session/two', revisit: { reason: 'Try again' } };
  code(() => f.register(causeId, revisit), 'MEMORY_DIRECTION_ALREADY_TESTED');
  const allowed = f.register(causeId, { ...revisit, provenance: { ...provenance, planner: 'planner@2' }, revisit: { reason: 'Planner preserves new scheduling metadata' } });
  assert.equal(f.read()[0].attempts.at(-1).id, allowed);
});

test('requires verified signed outcomes, stores aggregates only, and derives provenance-specific status', async t => {
  const { privateKey, publicKey } = generateKeyPairSync('ed25519');
  const f = fixture(t, { verifyOutcome: ({ qualification }) => {
    const previous = f.store.replayStore().get(`${qualification.signer_id}:${qualification.nonce}`);
    return previous !== null && canonicalJSON(previous) === canonicalJSON(qualification);
  } });
  const verifier = createAttestationVerifier({ publicKeys: { referee: publicKey }, replayStore: f.store.replayStore(), maxAgeMs: 10000, clockSkewMs: 0, now: f.now });
  const causeId = f.start();
  const attemptId = f.register(causeId);
  const childRef = f.child('child/one');
  const evidenceRef = f.evidence('evidence/private-case-id', childRef);
  const common = { stage: 'component', factory_id: 'factory', session_id: 'session/one', parent_ref: childRef, child_ref: childRef,
    profile_ref: childRef, evidence_ref: evidenceRef, signer_id: 'referee', verdict: 'NO_IMPROVEMENT',
    integrity_passed: true, mandatory_parent_tests_passed: true, guards_passed: true, run_size: 'full', profiler_attached: false,
    memory_cause_id: causeId, memory_attempt_id: attemptId, memory_cause_consistent: true,
    memory_outcome: { fixed: 2, missed: 0, unpredicted_regressions: 0, pass_rate_change: .1, hidden_input: 'private-prompt' },
    fresh_task_ids: ['protected-task'], measured: { parent_passes: 6, child_passes: 8, private_row: 'private-run' } };
  const signed = (nonce, overrides = {}) => {
    const payload = { ...common, nonce, issued_at: new Date(f.now()).toISOString(), expires_at: new Date(f.now() + 60000).toISOString(), ...overrides };
    return { ...payload, signature: sign(null, attestationBytes(payload), privateKey).toString('base64') };
  };
  const accept = (qualification, ref = evidenceRef) => f.write(() => f.memory().recordVerifiedOutcome(attemptId, { qualification, evidenceRef: ref }));
  const earlier = signed('earlier');
  code(() => accept(earlier), 'MEMORY_PREDICTION_REQUIRED');
  f.advance(1000);
  f.write(() => f.memory().beginAttempt(attemptId));
  code(() => accept(earlier), 'MEMORY_PREDICTION_LATE');
  const legitimate = signed('qualified');
  code(() => accept(legitimate), 'MEMORY_OUTCOME_UNVERIFIED');
  await verifier.verifyAttestation(legitimate, legitimate);
  code(() => accept({ ...legitimate, memory_outcome: { fixed: 100 } }), 'MEMORY_OUTCOME_UNVERIFIED');
  const wrong = signed('wrong', { memory_cause_id: 'mem/unrelated' });
  await verifier.verifyAttestation(wrong, wrong);
  accept(wrong);
  assert.equal(f.read()[0].status, 'hypothesis');
  assert.equal(f.read()[0].attempts[0].outcomes[0].fixed, null);
  accept(legitimate);
  accept(legitimate);
  const [entry] = f.read();
  assert.equal(entry.status, 'referee_confirmed');
  assert.equal(entry.attempts[0].outcomes.length, 2);
  assert.equal(entry.attempts[0].outcomes[1].fixed, 2);
  assert.equal(entry.attempts[0].outcomes[1].missed, 0);
  assert.equal(entry.attempts[0].outcomes[1].parent_passes, 6);
  assert.equal(entry.attempts[0].current, true);
  assert.equal(entry.attempts[0].outcomes[1].current, true);
  assert.doesNotMatch(JSON.stringify(entry), /private-prompt|private-run|private-case-id|protected-task|signature/);
  assert.ok(f.store.events().some(event => event.payload.outcome?.source_refs[0].id === evidenceRef.id));
  assert.equal(f.read({ currentProvenance: null })[0].status, 'advisory');
  assert.equal(f.read({ currentProvenance: { ...provenance, verifier: 'verifier@2' } })[0].status, 'advisory');
  assert.equal(f.read({ currentProvenance: { ...provenance, verifier: 'verifier@2' } })[0].attempts[0].outcomes[1].current, false);
  assert.equal(f.read({ currentProvenance: { ...provenance, machine: 'machine@2' } })[0].status, 'advisory');
  // An async callback cannot grant write authority through a merely truthy promise.
  const wrongAuthority = createMemory({ store: f.store, factoryId: 'factory', now: f.now, verifyOutcome: async () => true });
  code(() => f.write(() => wrongAuthority.recordVerifiedOutcome(attemptId, { qualification: legitimate, evidenceRef })), 'MEMORY_OUTCOME_UNVERIFIED');
  f.advance(1000);
  const contradiction = signed('contradiction', { stage: 'factory_confirmation', memory_cause_consistent: false });
  await verifier.verifyAttestation(contradiction, contradiction);
  accept(contradiction);
  assert.equal(f.read()[0].status, 'contradicted');
  f.reopen();
  assert.equal(f.read()[0].status, 'contradicted');
});

test('corrections and verified critic merges retain every original attempt and wording', t => {
  const { privateKey, publicKey } = generateKeyPairSync('ed25519');
  const bytes = (causeIds, rootCause) => Buffer.from(canonicalJSON({ causeIds, rootCause }));
  const f = fixture(t, { verifyMergeReview: ({ review, causeIds, entry }) => verify(null, bytes(causeIds, entry.rootCause), publicKey, Buffer.from(review.signature, 'base64')) });
  const first = f.start({ id: 'mem/first' });
  const attempt = f.register(first);
  const second = f.start({ id: 'mem/second', rootCause: 'Queue has no in-flight cap', opportunityRef: f.opportunity('opp/two') });
  const secondAttempt = f.register(second, { childRef: f.child('child/two'), sessionId: 'session/two' });
  code(() => f.write(() => f.memory().correctCause(first, { rootCause: 'Corrected', target: { kind: 'policy', name: 'policy' } })), 'INVALID_MEMORY_CORRECTION');
  const corrected = f.write(() => f.memory().correctCause(first, { id: 'mem/revised', rootCause: 'Queue admits work beyond its in-flight cap' }));
  const correction = f.write(() => f.memory().correctAttempt(attempt, { note: 'Clarified the proposed change', change: 'Bound concurrent requests' }));
  const merge = { id: 'mem/merged', rootCause: 'In-flight queue requests lack backpressure' };
  const oldEvents = f.store.events();
  code(() => f.write(() => f.memory().mergeCauses([corrected, second], { ...merge, review: { producer: { role: 'critic' }, signature: 'pretend' } })), 'MEMORY_MERGE_UNREVIEWED');
  const review = { signature: sign(null, bytes([corrected, second], merge.rootCause), privateKey).toString('base64') };
  const mergedId = f.write(() => f.memory().mergeCauses([corrected, second], { ...merge, review }));
  assert.deepEqual(f.store.events().slice(0, oldEvents.length), oldEvents);
  const [entry] = f.read();
  assert.equal(entry.id, mergedId);
  assert.deepEqual(entry.supersedes, [corrected, second]);
  assert.deepEqual(entry.attempts.map(item => item.id), [attempt, secondAttempt]);
  assert.equal(entry.attempts[0].change, 'Bound requests in flight');
  assert.equal(entry.attempts[0].current, false);
  assert.equal(entry.attempts[1].current, true);
  assert.equal(entry.attempts[0].corrections[0].id, correction);
  assert.equal(entry.attempts[0].corrections[0].supersedes, attempt);
  assert.ok(entry.aliases.includes('Queue attempts ignore backpressure'));
  assert.ok(entry.aliases.includes('Queue has no in-flight cap'));
  assert.equal(f.memory().citeCause(first), mergedId);
  assert.equal(f.memory().findCause({ causeClass: 'implementation', target, rootCause: ' QUEUE   HAS NO IN-FLIGHT CAP ' }), mergedId);
});

test('isolates memory from external roles, factories and protected replay cases', t => {
  const f = fixture(t);
  const causeId = f.start();
  f.register(causeId);
  const heldOpportunity = f.opportunity('opp/held');
  f.write(() => f.memory().citeCause(causeId, { causeClass: 'implementation', target, opportunityRef: heldOpportunity }));
  f.write(() => f.memory().citeCause(causeId, { causeClass: 'implementation', target, opportunityRef: heldOpportunity }));
  const heldDecision = f.put('opp/held-decision', 'opportunity', { symptom: 'Recurring queue timeout', runs: [], tasks: [],
    trigger: 'rsi_selected', source_opportunity_ref: heldOpportunity });
  const unrelated = f.start({ rootCause: 'Bad control hides idle time', causeClass: 'harness', opportunityRef: f.opportunity('opp/unrelated') });
  assert.deepEqual(f.read({ role: 'policy_update_agent', purpose: 'replay', excludedOpportunityRefs: [heldOpportunity] }).map(entry => entry.id), [unrelated]);
  assert.deepEqual(f.read({ role: 'policy_update_agent', purpose: 'replay', excludedOpportunityRefs: [heldDecision] }).map(entry => entry.id), [unrelated]);
  assert.deepEqual(f.read({ role: 'proposer', excludedSessionIds: ['session/one'] }).map(entry => entry.id), [unrelated]);
  assert.equal(f.read({ causeClass: 'implementation' })[0].opportunityRefs.length, 2);
  code(() => f.read({ purpose: 'replay' }), 'MEMORY_REPLAY_EXCLUSIONS_REQUIRED');
  for (const role of ['lab', 'referee', 'custodian', 'factory_coding_agent', 'planner', 'verifier']) code(() => f.read({ role }), 'MEMORY_READ_FORBIDDEN');
  assert.deepEqual(createMemory({ store: f.store, factoryId: 'another' }).read({ role: 'orchestrator' }), []);
  const foreign = f.opportunity('opp/foreign', { factory_id: 'another' });
  code(() => f.start({ opportunityRef: foreign }), 'INVALID_MEMORY_OPPORTUNITY');
});
