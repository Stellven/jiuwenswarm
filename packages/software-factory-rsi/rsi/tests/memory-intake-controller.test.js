import assert from 'node:assert/strict';
import { mkdtempSync, rmSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { Controller } from '../core/index.js';
import { createRecord, digest } from '../records/index.js';
import { Store } from '../store/index.js';

const time = Date.parse('2026-11-18T22:00:00Z');
const usage = { input_tokens: 18, cached_input_tokens: 4, output_tokens: 7 };
const result = { decision: 'needs_review', proposed_test: { question: 'Does event timing account for the measured gain?' } };
const model = 'rsi-test-model';
const code = (fn, expected) => assert.throws(fn, error => error.code === expected);

function setup(t) {
  const directory = mkdtempSync(join(tmpdir(), 'rsi-intake-controller-'));
  let store = new Store(directory);
  const make = () => new Controller({ store, factoryId: 'factory', profile: {}, now: () => time });
  let controller = make();
  t.after(() => { store.close(); rmSync(directory, { recursive: true, force: true }); });
  controller.setBudget({ id: 'budget/operator', expires_at: new Date(time + 3600000).toISOString(), spark_time_h: 0,
    tokens: 1000, model_calls: 5, hidden_loop_queries: { per_session: 0, lifetime: 0 }, concurrent_sessions: 1,
    improver_share: 0, autonomy_level_ceiling: 'A1', model_budget_mode: 'post_call_usage', model_calls_unit: 'codex_cli_invocations',
    post_call: { max_invocation_seconds: 60, max_context_bytes: 10000, max_output_bytes: 4096 }
  }, { role: 'human' });
  const artifact = (id, type, content, refs = []) => store.put(createRecord({ id, kind: 'artifact', factory_id: 'factory',
    producer: { role: 'orchestrator', skills: [], models: [model] }, refs, payload: { artifact_type: type, content } }));
  const evidenceRef = artifact('archive/evidence', 'public_change_context', { paired_difference: 0.05 });
  const otherRef = artifact('archive/other', 'public_change_context', { paired_difference: 0.03 });
  const skillRef = artifact('skill/diagnose', 'rsi_skill', { name: 'diagnose' });
  const intakeId = 'intake/engine-pair';
  const retain = (evidenceRefs = [evidenceRef], id = intakeId) => controller.retainMemoryIntake({
    id, evidenceRefs, provenance: { machine: 'local-fixture' }, reason: 'Reusable target unresolved'
  });
  const begin = (key, contextRefs = [evidenceRef]) => controller.beginModelInvocation({ key, contextRefs, skillRef, model,
    deadline: new Date(time + 60000).toISOString(), limits: { timeout_ms: 60000, max_output_bytes: 4096 } });
  const receipt = (call, { parsed = result, outcome = 'completed', refs = [...call.contextRefs, skillRef] } = {}) => {
    const raw = digest({ call: call.key, parsed, outcome });
    return artifact(`codex_receipt/${raw}`, 'codex_model_receipt', { key: call.key, model, purpose: 'diagnosis',
      binding_sha256: digest(call.contextRefs), raw_receipt_sha256: raw, capture_sha256: digest(parsed), usage, result: parsed, outcome }, refs);
  };
  const makeAssessment = (id, modelResultRef, evidenceRefs = [evidenceRef], parsed = result) =>
    artifact(id, 'rsi_memory_assessment', parsed, [modelResultRef, ...evidenceRefs]);
  const attach = (modelResultRef, assessmentRef, id = intakeId) => controller.attachMemoryIntakeAssessment({ intakeId: id, modelResultRef, assessmentRef });
  const complete = (call, resultRef, outcome = 'completed') => controller.completeModelInvocation(call.key, { usage, resultRef, outcome });
  return { get controller() { return controller; }, get store() { return store; }, evidenceRef, otherRef, retain,
    begin, receipt, complete, makeAssessment, attach, reopen() { store.close(); store = new Store(directory); controller = make(); } };
}

test('intake assessment attaches only the exact parsed result of its completed paid invocation', t => {
  const x = setup(t);
  x.retain();
  const call = x.begin('intake-assessment');
  const modelResultRef = x.receipt(call);
  const assessmentRef = x.makeAssessment('assessment/exact', modelResultRef);
  code(() => x.attach(modelResultRef, assessmentRef), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  x.complete(call, modelResultRef);
  const altered = x.makeAssessment('assessment/changed', modelResultRef, [x.evidenceRef], { ...result, claim: 'Invented success' });
  const omitted = x.makeAssessment('assessment/omitted-inputs', modelResultRef, []);
  const alternateModelResult = x.receipt(call, { parsed: { ...result, claim: 'Not the accounted result' } });
  code(() => x.attach(modelResultRef, altered), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  code(() => x.attach(modelResultRef, omitted), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  code(() => x.attach(alternateModelResult, x.makeAssessment('assessment/unaccounted', alternateModelResult)), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  assert.deepEqual(x.attach(modelResultRef, assessmentRef), assessmentRef);
  x.reopen();
  assert.deepEqual(x.attach(modelResultRef, assessmentRef), assessmentRef);
  const { entries, pendingIntakes } = x.controller.memoryContext('orchestrator');
  assert.deepEqual(entries, []);
  assert.equal(pendingIntakes[0].status, 'pending_attribution');
  assert.equal(pendingIntakes[0].assessments.length, 1);
  assert.equal(pendingIntakes[0].assessments[0].status, 'unconfirmed');
  assert.deepEqual(pendingIntakes, x.controller.readMemoryIntake('policy_update_agent'));
  assert.equal(x.controller.status().budget.spent.tokens, 25);
  assert.equal(x.controller.status().budget.spent.model_calls, 1);
  assert.deepEqual(x.store.ledger(), []);
  for (const role of ['lab', 'referee', 'custodian']) {
    code(() => x.controller.readMemoryIntake(role), 'MEMORY_READ_FORBIDDEN');
    for (const ref of [x.evidenceRef, modelResultRef, assessmentRef]) {
      code(() => x.controller.buildContext(role, [ref]), 'MEMORY_ACCESS_DENIED');
    }
    assert.equal(x.controller.buildContext(role, [x.otherRef]).length, 1);
  }
  assert.deepEqual(x.controller.memoryContext('critic', { purpose: 'replay', excludedSessionIds: ['held'] }).pendingIntakes, []);
});

test('intake assessment rejects old, failed or differently grounded model calls', t => {
  const x = setup(t);
  const old = x.begin('before-intake');
  const oldRef = x.receipt(old);
  x.complete(old, oldRef);
  x.retain();
  code(() => x.attach(oldRef, x.makeAssessment('assessment/old', oldRef)), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  const invalid = x.begin('invalid');
  const invalidRef = x.receipt(invalid, { outcome: 'invalid' });
  x.complete(invalid, invalidRef, 'invalid');
  code(() => x.attach(invalidRef, x.makeAssessment('assessment/invalid', invalidRef)), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  const unrelated = x.begin('wrong-context', [x.otherRef]);
  const unrelatedRef = x.receipt(unrelated);
  x.complete(unrelated, unrelatedRef);
  code(() => x.attach(unrelatedRef, x.makeAssessment('assessment/wrong-context', unrelatedRef)), 'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED');
  assert.deepEqual(x.controller.readMemoryIntake()[0].assessments, []);
});
