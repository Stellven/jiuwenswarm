import { ensure } from '../core/errors.js';
import { canonicalJSON, deepFreeze, validateReference } from '../records/index.js';
import { normalizeMemoryProvenance } from './index.js';

const EVENT = 'rsi_memory_intake';
const READERS = new Set(['orchestrator', 'proposer', 'critic', 'policy_update_agent']);
const same = (left, right) => canonicalJSON(left) === canonicalJSON(right);
const frozen = value => deepFreeze(structuredClone(value));

function exactRef(ref) {
  validateReference(ref);
  return { id: ref.id, sha256: ref.sha256 };
}

function named(value, label) {
  ensure(typeof value === 'string' && value.trim().length, 'INVALID_MEMORY_INTAKE', `${label} must be named`);
  return value.trim();
}

function project(events, factoryId) {
  const intakes = new Map();
  for (const event of events) {
    const { type, payload } = event;
    if (type !== EVENT || payload.factory_id !== factoryId) continue;
    if (payload.action === 'retained') intakes.set(payload.intake.id, { ...payload.intake, assessments: [] });
    if (payload.action === 'assessment_attached') intakes.get(payload.intakeId).assessments.push(payload.assessment);
  }
  return intakes;
}

/** Trusted-host intake for evidence that has yet to be attributed to a reusable target. */
export function createMemoryIntake({ store, factoryId, now = Date.now, verifyAssessment } = {}) {
  ensure(store && typeof store.events === 'function' && typeof store.appendEvent === 'function', 'INVALID_MEMORY_INTAKE', 'A memory event store is required');
  named(factoryId, 'Factory');
  const snapshot = () => project(store.events({ type: EVENT }), factoryId);
  const clock = () => new Date(now()).toISOString();
  const append = (action, fields) => store.appendEvent(EVENT, { factory_id: factoryId, action, ...fields });

  function visible(ref) {
    const record = store.resolve(ref);
    ensure(record.factory_id === factoryId && record.visibility === 'development', 'MEMORY_INTAKE_VISIBILITY', 'Intake references must be development-visible and from this factory');
    return record;
  }

  function retain({ id, evidenceRefs, provenance, reason } = {}) {
    id = named(id, 'Intake identity');
    ensure(Array.isArray(evidenceRefs) && evidenceRefs.length, 'INVALID_MEMORY_INTAKE', 'Intake requires immutable evidence references');
    const evidence = Array.from(evidenceRefs, ref => {
      const record = visible(ref);
      ensure(['artifact', 'evidence_bundle'].includes(record.kind), 'INVALID_MEMORY_INTAKE_EVIDENCE', 'Intake evidence must be an archived artifact or evidence bundle');
      return { ref: exactRef(ref), sourceCreatedAt: record.created_at };
    });
    ensure(new Set(evidence.map(item => canonicalJSON(item.ref))).size === evidence.length, 'INVALID_MEMORY_INTAKE_EVIDENCE', 'Intake evidence references must be distinct');
    const data = { id, evidenceRefs: evidence.map(item => item.ref), evidence, provenance: normalizeMemoryProvenance(provenance), reason: named(reason, 'Intake reason') };
    const existing = snapshot().get(id);
    if (existing) {
      const { retainedAt, status, assessments, ...original } = existing;
      ensure(same(original, data), 'MEMORY_INTAKE_CONFLICT', 'Intake identity is bound to different evidence, provenance or reason');
      return id;
    }
    append('retained', { intake: { ...data, retainedAt: clock(), status: 'pending_attribution' } });
    return id;
  }

  function attachAssessment({ intakeId, modelResultRef, assessmentRef } = {}) {
    const intake = snapshot().get(intakeId);
    ensure(intake, 'UNKNOWN_MEMORY_INTAKE', 'Unknown evidence intake');
    modelResultRef = exactRef(modelResultRef);
    assessmentRef = exactRef(assessmentRef);
    const modelResult = visible(modelResultRef);
    const assessment = visible(assessmentRef);
    ensure(modelResult.kind === 'artifact' && assessment.kind === 'artifact' && !same(modelResultRef, assessmentRef),
      'INVALID_MEMORY_INTAKE_ASSESSMENT', 'Assessment and model result must be distinct immutable artifacts');
    ensure(assessment.refs.some(ref => same(exactRef(ref), modelResultRef)),
      'INVALID_MEMORY_INTAKE_ASSESSMENT', 'Assessment must cite its exact model result');
    ensure(typeof verifyAssessment === 'function' &&
      verifyAssessment(frozen({ intakeId, modelResultRef, assessmentRef, modelResult, assessment, intake })) === true,
    'MEMORY_INTAKE_ASSESSMENT_UNVERIFIED', 'Assessment must derive from an exactly bound, accounted model result');
    const prior = intake.assessments.find(item => same(item.modelResultRef, modelResultRef) || same(item.assessmentRef, assessmentRef));
    if (prior) {
      ensure(same(prior.modelResultRef, modelResultRef) && same(prior.assessmentRef, assessmentRef), 'MEMORY_INTAKE_ASSESSMENT_CONFLICT', 'Assessment or result is already bound to different bytes');
      return frozen(assessmentRef);
    }
    append('assessment_attached', { intakeId, assessment: { modelResultRef, assessmentRef, status: 'unconfirmed', attachedAt: clock() } });
    return frozen(assessmentRef);
  }

  function read({ role, purpose, excludedIntakeIds = [] } = {}) {
    ensure(READERS.has(role), 'MEMORY_READ_FORBIDDEN', 'This role is outside RSI memory');
    ensure(Array.isArray(excludedIntakeIds), 'INVALID_MEMORY_INTAKE', 'Intake exclusions must be a list');
    // These artifacts describe historical outcomes, so retrospective replay receives none.
    if (purpose === 'replay') return frozen([]);
    const excluded = new Set(excludedIntakeIds);
    return frozen([...snapshot().values()].filter(intake => !excluded.has(intake.id)));
  }

  return Object.freeze({ retain, attachAssessment, read });
}
