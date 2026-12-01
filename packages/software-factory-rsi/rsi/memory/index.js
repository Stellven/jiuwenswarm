import { randomUUID } from 'node:crypto';
import { ensure } from '../core/errors.js';
import { canonicalJSON, deepFreeze, digest, validateReference } from '../records/index.js';

const CLASSES = new Set(['implementation', 'harness', 'upstream_input', 'binding_composition', 'verifier', 'missing_cc']);
const TARGETS = new Set(['cc', 'verifier', 'planner', 'rsi_skill', 'rsi_code', 'policy']);
const READERS = new Set(['orchestrator', 'proposer', 'critic', 'policy_update_agent']);
const VERSIONS = ['cc', 'verifier', 'planner', 'library_workflow', 'rsi_skills', 'rsi_code', 'policy_version', 'model', 'machine', 'target_ref', 'environment_ref'];
const REQUIRED_VERSIONS = ['verifier', 'planner', 'rsi_skills', 'rsi_code', 'policy_version', 'model'];
const STAGES = new Set(['proposed', 'critic_review', 'liveness', 'evaluation', 'fresh_runs', 'live']);
const REFEREE_STAGES = new Set(['component', 'factory_confirmation', 'improver_replay', 'improver_confirmation']);
const REFEREE_VERDICTS = new Set(['QUALIFIED', 'NO_IMPROVEMENT', 'INVALID', 'ERROR']);
const EXPERIMENT_OPS = new Set(['submit_lab_experiment', 'request_qualification', 'submit_factory_attempt']);
const EVENT = 'rsi_memory';

const same = (left, right) => canonicalJSON(left) === canonicalJSON(right);
const frozen = value => deepFreeze(structuredClone(value));
const sameRef = (left, right) => Boolean(left && right && left.id === right.id && left.sha256 === right.sha256);
const normalize = value => value.trim().replace(/\s+/g, ' ').toLowerCase();
const utc = value => typeof value === 'string' && /Z$/.test(value) && Number.isFinite(Date.parse(value));
const count = value => Number.isSafeInteger(value) && value >= 0 ? value : null;
const fraction = value => Number.isFinite(value) && value >= -1 && value <= 1 ? value : null;
const bool = value => typeof value === 'boolean' ? value : null;

function named(value, label) {
  ensure(typeof value === 'string' && value.trim(), 'INVALID_MEMORY', `${label} must be named`);
  return value.trim();
}

function strings(values, label, required = false) {
  ensure(Array.isArray(values) && (!required || values.length), 'INVALID_MEMORY', `${label} requires a list`);
  return [...new Set(Array.from(values, value => named(value, label)))];
}

function exactRef(ref) {
  validateReference(ref);
  return { id: ref.id, sha256: ref.sha256 };
}

function version(value, key) {
  if (value == null) return null;
  if (key === 'rsi_skills' && Array.isArray(value)) return Array.from(value, exactRef).sort((left, right) => left.id.localeCompare(right.id) || left.sha256.localeCompare(right.sha256));
  if (key.endsWith('_ref') || typeof value === 'object') return exactRef(value);
  return named(value, key);
}

function stamp(value = {}) {
  ensure(value && typeof value === 'object' && !Array.isArray(value), 'INVALID_MEMORY', 'Memory provenance must be a mapping');
  const provenance = Object.fromEntries(VERSIONS.map(key => [key, version(value[key], key)]));
  const window = value.telemetry_window;
  ensure(window == null || (utc(window.from) && utc(window.to) && Date.parse(window.from) <= Date.parse(window.to)), 'INVALID_MEMORY', 'Telemetry window requires ordered UTC bounds');
  return { ...provenance, telemetry_window: window == null ? null : { from: window.from, to: window.to } };
}

export { stamp as normalizeMemoryProvenance };

function comparable(current, recorded, targetKind) {
  if (!current) return false;
  const required = targetKind === 'cc' ? [...REQUIRED_VERSIONS, 'cc'] : REQUIRED_VERSIONS;
  return required.every(key => current[key] !== null && recorded[key] !== null && (!Array.isArray(recorded[key]) || recorded[key].length)) &&
    VERSIONS.every(key => same(current[key], recorded[key]));
}

function differentVersion(left, right) {
  return VERSIONS.some(key => left[key] !== null && right[key] !== null && !same(left[key], right[key]));
}

function targetOf(target) {
  ensure(TARGETS.has(target?.kind), 'INVALID_MEMORY_TARGET', 'Unknown policy memory target');
  return { kind: target.kind, name: named(target.name, 'Target name') };
}

function causeClassOf(causeClass) {
  ensure(CLASSES.has(causeClass), 'INVALID_MEMORY_CAUSE', 'Unknown policy cause class');
  return causeClass;
}

function currentCause(state, id) {
  let entry = state.causes.get(id);
  ensure(entry, 'UNKNOWN_MEMORY_CAUSE', 'Unknown RSI memory entry');
  while (entry.supersededBy) entry = state.causes.get(entry.supersededBy);
  return entry;
}

function matchingCause(state, causeClass, target, wordings) {
  const normalized = new Set(wordings.map(normalize));
  return [...state.causes.values()].find(entry => !entry.supersededBy && entry.causeClass === causeClass && same(entry.target, target) &&
    [entry.rootCause, ...entry.aliases].some(wording => normalized.has(normalize(wording))));
}

function entryAttempts(state, entry) {
  const causes = new Set([entry.id, ...entry.ancestors]);
  return [...state.attempts.values()].filter(attempt => causes.has(attempt.causeId));
}

function project(events, factoryId) {
  const state = { causes: new Map(), attempts: new Map(), ledger: new Map(), experiments: [] };
  for (const event of events) {
    const { payload: p } = event;
    if (p?.factory_id !== factoryId) continue;
    if (event.type === 'ledger') state.ledger.set(event.id, p);
    if (event.type === 'operation_intent' && EXPERIMENT_OPS.has(p.operation) && p.request?.child_ref) state.experiments.push(p);
    if (event.type !== EVENT) continue;
    switch (p.action) {
      case 'cause_opened':
      case 'cause_corrected':
      case 'causes_merged':
        state.causes.set(p.entry.id, { ...p.entry, supersededBy: null });
        for (const id of p.entry.supersedes) state.causes.get(id).supersededBy = p.entry.id;
        break;
      case 'cause_cited': {
        const entry = state.causes.get(p.causeId);
        entry.opportunityRefs = [...entry.opportunityRefs, p.opportunityRef];
        break;
      }
      case 'attempt_registered':
        state.attempts.set(p.attempt.id, { ...p.attempt, startedAt: null, lifecycle: [], outcomes: [], corrections: [] });
        break;
      case 'attempt_started':
        state.attempts.get(p.attemptId).startedAt = p.recorded_at;
        break;
      case 'ledger_linked':
        state.attempts.get(p.attemptId).lifecycle.push(p.lifecycle);
        break;
      case 'outcome_verified':
        state.attempts.get(p.attemptId).outcomes.push({ ...p.outcome, sequence: event.seq });
        break;
      case 'attempt_corrected':
        state.attempts.get(p.correction.attemptId).corrections.push(p.correction);
        break;
    }
  }
  return state;
}

function evidenceStatus(entry, attempts, provenance) {
  const decisive = attempts.filter(attempt => entry.evidenceCauses.includes(attempt.causeId))
    .flatMap(attempt => attempt.outcomes.filter(outcome => outcome.cause_consistent !== null))
    .sort((left, right) => right.sequence - left.sequence);
  const current = decisive.find(outcome => comparable(provenance, outcome.provenance, entry.target.kind));
  if (current) return current.cause_consistent ? 'referee_confirmed' : 'contradicted';
  const latest = attempts.at(-1)?.provenance ?? entry.provenance;
  return decisive.length || (provenance && differentVersion(provenance, latest)) ? 'advisory' : 'hypothesis';
}

/** Controller-owned writer. Mutations participate in the controller's Store transaction. */
export function createMemory({ store, factoryId, now = Date.now, verifyOutcome, verifyMergeReview } = {}) {
  ensure(store && typeof store.events === 'function' && typeof store.appendEvent === 'function', 'INVALID_MEMORY', 'A memory event store is required');
  named(factoryId, 'Factory');
  const snapshot = () => project(store.events(), factoryId);
  const append = (action, fields, recordedAt = new Date(now()).toISOString()) =>
    store.appendEvent(EVENT, { factory_id: factoryId, action, recorded_at: recordedAt, ...fields });

  function opportunity(ref) {
    const record = store.resolve(ref);
    ensure(record.factory_id === factoryId && record.kind === 'opportunity' && record.visibility === 'development', 'INVALID_MEMORY_OPPORTUNITY', 'Memory requires a development-visible opportunity from its factory');
    return exactRef(ref);
  }

  function findCause({ causeClass, target, rootCause } = {}) {
    return matchingCause(snapshot(), causeClassOf(causeClass), targetOf(target), [named(rootCause, 'Root cause')])?.id ?? null;
  }

  function openCause({ id = `mem/${randomUUID()}`, causeClass, target, rootCause, aliases = [], opportunityRef, provenance } = {}) {
    const state = snapshot();
    id = named(id, 'Cause identity');
    const entry = {
      id, causeClass: causeClassOf(causeClass), target: targetOf(target),
      rootCause: named(rootCause, 'Root cause'), aliases: strings(aliases, 'Alias'),
      opportunityRefs: [opportunity(opportunityRef)], provenance: stamp(provenance),
      supersedes: [], ancestors: [], evidenceCauses: [id]
    };
    ensure(!state.causes.has(id), 'REPEATED_MEMORY_CAUSE', 'Cause identity is already recorded');
    ensure(!matchingCause(state, entry.causeClass, entry.target, [entry.rootCause, ...entry.aliases]), 'REPEATED_MEMORY_CAUSE', 'Cite the existing root cause');
    append('cause_opened', { entry });
    return id;
  }

  function citeCause(id, { causeClass, target, opportunityRef } = {}) {
    const entry = currentCause(snapshot(), id);
    ensure((causeClass === undefined || entry.causeClass === causeClass) && (target === undefined || same(entry.target, targetOf(target))), 'MEMORY_CAUSE_MISMATCH', 'Memory entry does not match the diagnosed class and target');
    if (opportunityRef) {
      const ref = opportunity(opportunityRef);
      if (!entry.opportunityRefs.some(existing => sameRef(existing, ref))) append('cause_cited', { causeId: entry.id, opportunityRef: ref });
    }
    return entry.id;
  }

  function registerAttempt({ causeId, sessionId, childRef, change, rationale, prediction, provenance, opportunityRef, mechanism, revisit } = {}) {
    const state = snapshot();
    const entry = currentCause(state, causeId);
    const child = store.resolve(childRef);
    ensure(child.factory_id === factoryId && child.visibility === 'development', 'MEMORY_ATTEMPT_MISMATCH', 'Attempt child must be development-visible in its factory');
    const recordedAt = new Date(now()).toISOString();
    const prior = entryAttempts(state, entry);
    ensure(prediction && typeof prediction === 'object' && Object.keys(prediction).every(key => ['willFix', 'mustNotBreak'].includes(key)), 'INVALID_MEMORY_PREDICTION', 'Provide prediction signatures and guards. Only the controller timestamps predictions');
    const attempt = {
      id: `mem-attempt/${randomUUID()}`, causeId: entry.id, sessionId: named(sessionId, 'Session identity'),
      opportunityRef: opportunityRef ? opportunity(opportunityRef) : entry.opportunityRefs[0], childRef: exactRef(childRef),
      change: named(change, 'Change'), rationale: named(rationale, 'Rationale'), mechanism: named(mechanism ?? change, 'Mechanism'),
      prediction: { registeredAt: recordedAt, willFix: strings(prediction.willFix, 'Predicted public failure signatures', true), mustNotBreak: strings(prediction.mustNotBreak, 'Success habits') },
      provenance: stamp(provenance), revisit: null
    };
    ensure(![...state.attempts.values()].some(item => item.sessionId === attempt.sessionId && sameRef(item.childRef, attempt.childRef)), 'MEMORY_PREDICTION_LATE', 'A child already has a frozen prediction in this session');
    ensure(!state.experiments.some(item => item.sessionId === attempt.sessionId && sameRef(item.request.child_ref, attempt.childRef)) &&
      ![...state.ledger.values()].some(item => item.session_id === attempt.sessionId && sameRef(item.change?.child_ref, attempt.childRef)), 'MEMORY_PREDICTION_LATE', 'A child with existing experiment or ledger activity cannot acquire a historical prediction');
    const tested = prior.filter(item => normalize(item.mechanism) === normalize(attempt.mechanism) &&
      (item.startedAt || (item.sessionId !== attempt.sessionId && item.lifecycle.some(lifecycle => lifecycle.result === 'critic_rejected'))));
    if (tested.length) {
      ensure(revisit?.reason, 'MEMORY_DIRECTION_ALREADY_TESTED', 'A tested direction requires a revisit justification');
      const reason = named(revisit.reason, 'Revisit justification');
      const inputs = revisit.evidenceRefs ?? [];
      ensure(Array.isArray(inputs), 'INVALID_MEMORY', 'Revisit evidence must be a list of immutable references');
      const used = tested.flatMap(item => [...(item.revisit?.evidenceRefs ?? []), ...item.outcomes.flatMap(outcome => outcome.source_refs)]);
      const evidenceRefs = Array.from(inputs, ref => {
        const record = store.resolve(ref);
        ensure(record.kind === 'evidence_bundle' && record.factory_id === factoryId && record.visibility === 'development', 'INVALID_MEMORY_REVISIT', 'Revisit evidence must be a development-visible evidence bundle from this factory');
        return exactRef(ref);
      });
      const newEvidence = evidenceRefs.some(ref => !used.some(old => sameRef(old, ref)));
      ensure(newEvidence || tested.every(item => differentVersion(item.provenance, attempt.provenance)), 'MEMORY_DIRECTION_ALREADY_TESTED', 'A tested direction needs new evidence or a changed dependency');
      attempt.revisit = { reason, evidenceRefs };
    }
    append('attempt_registered', { attempt }, recordedAt);
    return attempt.id;
  }

  function getAttempt(state, attemptId) {
    const attempt = state.attempts.get(attemptId);
    ensure(attempt, 'MEMORY_PREDICTION_REQUIRED', 'Register an immutable prediction before the experiment');
    return attempt;
  }

  function beginAttempt(attemptId) {
    const attempt = getAttempt(snapshot(), attemptId);
    if (attempt.startedAt) return attempt.startedAt;
    ensure(attempt.lifecycle.every(item => item.result === 'proposed'), 'MEMORY_PREDICTION_LATE', 'An already stopped attempt cannot be evaluated');
    const recordedAt = new Date(now()).toISOString();
    ensure(Date.parse(recordedAt) >= Date.parse(attempt.prediction.registeredAt), 'MEMORY_PREDICTION_LATE', 'Experiment clock precedes prediction registration');
    append('attempt_started', { attemptId }, recordedAt);
    return recordedAt;
  }

  function recordLedger(attemptId, ledgerEventId, { reached } = {}) {
    const state = snapshot();
    const attempt = getAttempt(state, attemptId);
    const ledger = state.ledger.get(ledgerEventId);
    ensure(ledger && ledger.session_id === attempt.sessionId && sameRef(ledger.change?.child_ref, attempt.childRef) &&
      (ledger.memory_attempt_id == null || ledger.memory_attempt_id === attemptId), 'MEMORY_LEDGER_MISMATCH', 'Lifecycle requires the immutable ledger row for this factory, session and child');
    ensure(STAGES.has(reached), 'INVALID_MEMORY', 'Unknown attempt lifecycle stage');
    const existing = attempt.lifecycle.find(item => item.ledgerEventId === ledgerEventId);
    if (existing) {
      ensure(existing.reached === reached, 'MEMORY_LIFECYCLE_CONFLICT', 'Ledger stage is already recorded');
      return;
    }
    const lifecycle = { ledgerEventId, reached, result: named(ledger.outcome, 'Ledger result'), reason: typeof ledger.reason === 'string' ? ledger.reason : null, recordedAt: ledger.recorded_at ?? null };
    append('ledger_linked', { attemptId, lifecycle });
  }

  function recordVerifiedOutcome(attemptId, { qualification, evidenceRef, provenance } = {}) {
    const attempt = getAttempt(snapshot(), attemptId);
    ensure(attempt.startedAt, 'MEMORY_PREDICTION_REQUIRED', 'An experiment must start after its prediction before an outcome can be recorded');
    ensure(qualification && qualification.factory_id === factoryId && qualification.session_id === attempt.sessionId &&
      sameRef(qualification.child_ref, attempt.childRef) && sameRef(qualification.evidence_ref, evidenceRef) &&
      REFEREE_STAGES.has(qualification.stage) && REFEREE_VERDICTS.has(qualification.verdict) &&
      typeof qualification.signature === 'string' && qualification.signature.length && utc(qualification.issued_at), 'MEMORY_OUTCOME_MISMATCH', 'Signed outcome must bind the exact experiment and evidence');
    ensure(Date.parse(qualification.issued_at) >= Date.parse(attempt.startedAt), 'MEMORY_PREDICTION_LATE', 'Referee issued its result before this attempt started');
    ensure(typeof verifyOutcome === 'function' && verifyOutcome({ qualification: frozen(qualification), evidenceRef: exactRef(evidenceRef), attempt: frozen(attempt) }) === true, 'MEMORY_OUTCOME_UNVERIFIED', 'The controller must verify the independent signature and bound evidence first');
    const evidence = store.resolve(evidenceRef);
    ensure(evidence.kind === 'evidence_bundle' && evidence.factory_id === factoryId && ['lab', 'referee', 'custodian'].includes(evidence.producer.role) &&
      (!evidence.payload.child_ref || sameRef(evidence.payload.child_ref, attempt.childRef)), 'MEMORY_OUTCOME_MISMATCH', 'Signed outcome requires a matching independent evidence bundle');
    const qualificationDigest = digest(qualification);
    const previous = attempt.outcomes.find(outcome => outcome.qualificationDigest === qualificationDigest);
    if (previous) return { qualificationDigest, causeConsistent: previous.cause_consistent };
    const measured = qualification.measured ?? {};
    const integrity = qualification.integrity_passed === true && qualification.run_size === 'full' && qualification.profiler_attached === false;
    const supports = ['QUALIFIED', 'NO_IMPROVEMENT'].includes(qualification.verdict) &&
      qualification.mandatory_parent_tests_passed === true && qualification.guards_passed === true;
    const rejects = ['QUALIFIED', 'NO_IMPROVEMENT'].includes(qualification.verdict) && qualification.mandatory_parent_tests_passed === true;
    const bindsCause = qualification.memory_cause_id === attempt.causeId && qualification.memory_attempt_id === attempt.id;
    const memory = bindsCause ? qualification.memory_outcome ?? {} : {};
    const recordedProvenance = provenance === undefined ? attempt.provenance : stamp(provenance);
    ensure(!differentVersion(attempt.provenance, recordedProvenance), 'MEMORY_OUTCOME_MISMATCH', 'Outcome provenance differs from the frozen attempt');
    const outcome = {
      qualificationDigest, stage: qualification.stage, verdict: qualification.verdict, issuedAt: qualification.issued_at,
      source_refs: [exactRef(evidenceRef)], development_source: evidence.visibility === 'development', provenance: recordedProvenance,
      cause_consistent: integrity && bindsCause && ((supports && qualification.memory_cause_consistent === true) || (rejects && qualification.memory_cause_consistent === false)) ? qualification.memory_cause_consistent : null,
      fixed: count(memory.fixed), missed: count(memory.missed), unpredicted_regressions: count(memory.unpredicted_regressions),
      parent_passes: count(measured.parent_passes ?? measured.counts?.A ?? evidence.payload.counts.A),
      child_passes: count(measured.child_passes ?? measured.counts?.B ?? evidence.payload.counts.B),
      pass_rate_change: fraction(memory.pass_rate_change ?? measured.pass_rate_gain), guards_held: bool(qualification.guards_passed)
    };
    append('outcome_verified', { attemptId, outcome });
    return { qualificationDigest, causeConsistent: outcome.cause_consistent };
  }

  function successor(state, entries, { id = `mem/${randomUUID()}`, rootCause, aliases = [] } = {}) {
    id = named(id, 'New cause identity');
    ensure(!state.causes.has(id), 'REPEATED_MEMORY_CAUSE', 'Corrections and merges require a fresh cause identity');
    const [previous] = entries;
    const statement = named(rootCause ?? previous.rootCause, 'Root cause');
    const wordings = entries.flatMap(entry => [entry.rootCause, ...entry.aliases]);
    const opportunityRefs = [...new Map(entries.flatMap(entry => entry.opportunityRefs).map(ref => [canonicalJSON(ref), ref])).values()];
    return {
      id, causeClass: previous.causeClass, target: previous.target, rootCause: statement,
      aliases: [...new Set([...wordings, ...strings(aliases, 'Alias')])].filter(wording => wording !== statement),
      opportunityRefs, provenance: previous.provenance, supersedes: entries.map(entry => entry.id),
      ancestors: [...new Set(entries.flatMap(entry => [entry.id, ...entry.ancestors]))], evidenceCauses: [id]
    };
  }

  function correctCause(previousId, correction) {
    ensure(correction && Object.keys(correction).every(key => ['id', 'rootCause', 'aliases'].includes(key)), 'INVALID_MEMORY_CORRECTION', 'Cause correction can revise the statement or aliases');
    const state = snapshot();
    const previous = currentCause(state, previousId);
    ensure(previous.id === previousId, 'STALE_MEMORY_CAUSE', 'Correct the current memory revision');
    const entry = successor(state, [previous], correction);
    if (normalize(entry.rootCause) === normalize(previous.rootCause)) entry.evidenceCauses.push(...previous.evidenceCauses);
    append('cause_corrected', { entry });
    return entry.id;
  }

  function correctAttempt(attemptId, details) {
    ensure(details && Object.keys(details).every(key => ['note', 'change', 'rationale'].includes(key)), 'INVALID_MEMORY_CORRECTION', 'Attempt correction can annotate its change or rationale');
    const attempt = getAttempt(snapshot(), attemptId);
    const correction = {
      id: `mem-correction/${randomUUID()}`, attemptId,
      supersedes: attempt.corrections.at(-1)?.id ?? attemptId,
      note: named(details.note, 'Correction note'),
      change: details.change === undefined ? null : named(details.change, 'Corrected change'),
      rationale: details.rationale === undefined ? null : named(details.rationale, 'Corrected rationale'),
      recordedAt: new Date(now()).toISOString()
    };
    append('attempt_corrected', { correction }, correction.recordedAt);
    return correction.id;
  }

  function mergeCauses(ids, { review, ...merge } = {}) {
    ensure(Array.isArray(ids) && new Set(ids).size === ids.length && ids.length >= 2, 'INVALID_MEMORY_MERGE', 'A merge requires distinct cause identities');
    const state = snapshot();
    const entries = Array.from(ids, id => currentCause(state, id));
    ensure(entries.every((entry, index) => entry.id === ids[index] && entry.causeClass === entries[0].causeClass && same(entry.target, entries[0].target)), 'INVALID_MEMORY_MERGE', 'Merge current entries for the same cause class and target');
    const entry = successor(state, entries, merge);
    ensure(typeof verifyMergeReview === 'function' && review && verifyMergeReview(frozen({ review, causeIds: ids, entry })) === true, 'MEMORY_MERGE_UNREVIEWED', 'A verified independent critic review of this exact merge is required');
    entry.evidenceCauses.push(...new Set(entries.flatMap(previous => previous.evidenceCauses)));
    append('causes_merged', { entry, reviewDigest: digest(review) });
    return entry.id;
  }

  function replaySources(refs) {
    const excluded = new Map();
    for (const initial of refs) {
      let ref = exactRef(initial);
      while (ref && !excluded.has(canonicalJSON(ref))) {
        const source = store.resolve(ref);
        ensure(source.factory_id === factoryId && source.kind === 'opportunity', 'INVALID_MEMORY_OPPORTUNITY', 'Replay exclusions require retained factory opportunities');
        excluded.set(canonicalJSON(ref), ref);
        const upstream = source.payload.source_opportunity_ref;
        ref = upstream ? exactRef(upstream) : null;
      }
    }
    return excluded;
  }

  function read({ role, causeClass, targetKind, targetName, currentProvenance, excludedOpportunityRefs = [], excludedSessionIds = [], purpose } = {}) {
    ensure(READERS.has(role), 'MEMORY_READ_FORBIDDEN', 'This role is outside RSI memory');
    if (causeClass !== undefined) causeClassOf(causeClass);
    ensure(targetKind === undefined || TARGETS.has(targetKind), 'INVALID_MEMORY_TARGET', 'Unknown policy memory target');
    ensure(Array.isArray(excludedOpportunityRefs) && Array.isArray(excludedSessionIds), 'INVALID_MEMORY', 'Replay exclusions must be lists');
    if (purpose === 'replay') ensure(excludedOpportunityRefs.length || excludedSessionIds.length, 'MEMORY_REPLAY_EXCLUSIONS_REQUIRED', 'Replay requires protected opportunity or session exclusions');
    const excluded = replaySources(excludedOpportunityRefs);
    const sessions = new Set(excludedSessionIds);
    const state = snapshot();
    const entries = [];
    for (const entry of state.causes.values()) {
      if (entry.supersededBy || (causeClass !== undefined && entry.causeClass !== causeClass) ||
          (targetKind !== undefined && entry.target.kind !== targetKind) || (targetName !== undefined && entry.target.name !== targetName)) continue;
      const attempts = entryAttempts(state, entry);
      const refs = [...entry.opportunityRefs, ...attempts.map(attempt => attempt.opportunityRef)];
      if (attempts.some(attempt => sessions.has(attempt.sessionId)) || refs.some(ref => excluded.has(canonicalJSON(ref)))) continue;
      const current = typeof currentProvenance === 'function' ? currentProvenance(frozen(entry.target)) : currentProvenance;
      const provenance = current ? stamp(current) : null;
      const status = evidenceStatus(entry, attempts, provenance);
      const isCurrent = recorded => comparable(provenance, recorded, entry.target.kind);
      const { ancestors, evidenceCauses, supersededBy, ...view } = entry;
      entries.push({ ...view, status, attempts: attempts.map(attempt => ({
        ...attempt, current: isCurrent(attempt.provenance) && entry.evidenceCauses.includes(attempt.causeId),
        outcomes: attempt.outcomes.map(({ sequence, development_source, ...outcome }) => ({
          ...outcome, source_refs: development_source ? outcome.source_refs : [],
          current: isCurrent(outcome.provenance) && entry.evidenceCauses.includes(attempt.causeId)
        }))
      })) });
    }
    return frozen(entries);
  }

  return Object.freeze({ findCause, openCause, citeCause, registerAttempt, beginAttempt, recordLedger, recordVerifiedOutcome, correctCause, correctAttempt, mergeCauses, read });
}
