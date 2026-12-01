import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { createMemory } from '../memory/index.js';
import { createMemoryIntake } from '../memory/intake.js';
import { canonicalJSON, createRecord } from '../records/index.js';
import { Store } from '../store/index.js';

const time = Date.parse('2026-11-18T21:00:00Z');
const originalTime = '2026-11-16T10:32:17Z';
const code = (fn, expected) => assert.throws(fn, error => error.code === expected);

function fixture(t, verifyAssessment) {
  const path = mkdtempSync(join(tmpdir(), 'rsi-intake-'));
  let store = new Store(path);
  const intake = () => createMemoryIntake({ store, factoryId: 'factory', now: () => time, verifyAssessment });
  const write = fn => store.transaction(fn);
  const put = (id, artifactType, content, fields = {}) => store.put(createRecord({
    id, kind: 'artifact', factory_id: 'factory', created_at: originalTime,
    payload: { artifact_type: artifactType, content }, ...fields
  }));
  const source = put('evidence/causal-run', 'rsi_memory_intake_evidence', { measured_gain: 0.038, boundary: 'engine request' });
  const input = { id: 'intake/causal-run', evidenceRefs: [source], provenance: {
    telemetry_window: { from: '2026-11-16T10:00:00Z', to: '2026-11-16T10:32:17Z' }
  }, reason: 'Reusable factory target is unresolved' };
  const retain = (changes = {}) => write(() => intake().retain({ ...input, ...changes }));
  t.after(() => { store.close(); rmSync(path, { force: true, recursive: true }); });
  return { get store() { return store; }, reopen() { store.close(); store = new Store(path); }, intake, source, input, put, write, retain };
}

test('retains exact historical evidence once without creating a cause, attempt or outcome', t => {
  const f = fixture(t);
  assert.equal(f.retain(), f.input.id);
  assert.equal(f.retain(), f.input.id);
  assert.equal(f.store.events().length, 1);
  code(() => f.retain({ reason: 'New fabricated context' }), 'MEMORY_INTAKE_CONFLICT');
  f.reopen();
  const [entry] = f.intake().read({ role: 'orchestrator' });
  assert.equal(entry.status, 'pending_attribution');
  assert.deepEqual(entry.evidenceRefs, [f.source]);
  assert.deepEqual(entry.evidence, [{ ref: f.source, sourceCreatedAt: originalTime }]);
  assert.equal(entry.retainedAt, new Date(time).toISOString());
  assert.equal(entry.provenance.telemetry_window.to, originalTime);
  assert.deepEqual(entry.assessments, []);
  assert.deepEqual(createMemory({ store: f.store, factoryId: 'factory' }).read({ role: 'orchestrator' }), []);
  assert.deepEqual(f.store.ledger(), []);
});

test('binds an unconfirmed assessment to exact accounted model output', t => {
  let authorized;
  const f = fixture(t, candidate => Boolean(authorized && candidate.intakeId === authorized.intakeId &&
    canonicalJSON(candidate.modelResultRef) === canonicalJSON(authorized.modelResultRef) &&
    canonicalJSON(candidate.assessmentRef) === canonicalJSON(authorized.assessmentRef)));
  const intakeId = f.retain();
  const modelResultRef = f.put('model/accounted', 'rsi_memory_intake_model_result', { text: 'Test the synchronization mechanism' });
  const assessmentRef = f.put('assessment/one', 'rsi_memory_intake_assessment', { next_experiment: 'Synchronization ablation' }, { refs: [modelResultRef, f.source] });
  const fabricated = f.put('assessment/fabricated', 'rsi_memory_intake_assessment', { next_experiment: 'Changed experiment' }, { refs: [modelResultRef] });
  const unlinked = f.put('assessment/unlinked', 'rsi_memory_intake_assessment', { next_experiment: 'Missing model reference' });
  const attach = (invocation, assessment) => f.write(() => f.intake().attachAssessment({ intakeId, modelResultRef: invocation, assessmentRef: assessment }));
  code(() => attach(modelResultRef, unlinked), 'INVALID_MEMORY_INTAKE_ASSESSMENT');
  code(() => attach(modelResultRef, assessmentRef), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  authorized = { intakeId, modelResultRef, assessmentRef };
  code(() => attach(modelResultRef, fabricated), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  assert.deepEqual(attach(modelResultRef, assessmentRef), assessmentRef);
  assert.deepEqual(attach(modelResultRef, assessmentRef), assessmentRef);
  const badAuthority = createMemoryIntake({ store: f.store, factoryId: 'factory', verifyAssessment: async () => true });
  code(() => badAuthority.attachAssessment({ intakeId, modelResultRef, assessmentRef }), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  f.reopen();
  const [entry] = f.intake().read({ role: 'critic' });
  assert.equal(entry.status, 'pending_attribution');
  assert.deepEqual(entry.assessments, [{ modelResultRef, assessmentRef, status: 'unconfirmed', attachedAt: new Date(time).toISOString() }]);
  assert.throws(() => entry.assessments[0].status = 'referee_confirmed', TypeError);
  assert.equal(f.store.events().length, 2);
});

test('restricts intake to public same-factory inputs and excludes it from replay', t => {
  const f = fixture(t);
  const hidden = f.put('evidence/protected', 'rsi_memory_intake_evidence', {}, { visibility: 'custodian_only' });
  const foreign = f.put('evidence/foreign', 'rsi_memory_intake_evidence', {}, { factory_id: 'other' });
  code(() => f.retain({ evidenceRefs: [hidden] }), 'MEMORY_INTAKE_VISIBILITY');
  code(() => f.retain({ evidenceRefs: [foreign] }), 'MEMORY_INTAKE_VISIBILITY');
  code(() => f.retain({ evidenceRefs: [{ ...f.source, sha256: 'f'.repeat(64) }] }), 'FORGED_REFERENCE');
  code(() => f.retain({ evidenceRefs: [f.source, f.source] }), 'INVALID_MEMORY_INTAKE_EVIDENCE');
  f.retain();
  for (const role of ['lab', 'referee', 'custodian', 'factory_coding_agent', 'planner', 'verifier']) {
    code(() => f.intake().read({ role }), 'MEMORY_READ_FORBIDDEN');
  }
  assert.equal(f.intake().read({ role: 'policy_update_agent' }).length, 1);
  assert.deepEqual(f.intake().read({ role: 'proposer', purpose: 'replay' }), []);
  assert.deepEqual(f.intake().read({ role: 'critic', excludedIntakeIds: [f.input.id] }), []);
  assert.deepEqual(createMemoryIntake({ store: f.store, factoryId: 'other' }).read({ role: 'orchestrator' }), []);
});
