import { canonicalJSON, createRecord, digest, validateReference } from '../../rsi/records/index.js';
import { checkOpportunityBudget, comparisonKey, observe } from '../../rsi/workflow/evidence.js';
import { createM2ObservationAdapter } from './index.js';
import { inspectAuthorChangeScope, inspectFactoryRevision } from './inspection.js';

const reviewSchema = 'software-factory-rsi/m2-opportunity-review/1';
const named = value => typeof value === 'string' && value.trim().length > 0;
const identity = ref => canonicalJSON([ref.id, ref.sha256]);

// A retry reuses the original timestamp and verifies the retained artifact bytes.
export function retain(controller, kind, payload, refs = [], role = 'controller') {
  const { store, factoryId } = controller;
  const id = 'm2/' + digest({factoryId, kind, payload, refs, role});
  return store.transaction(() => {
    const row = store.db.prepare('SELECT sha256 FROM records WHERE id=?').get(id);
    if (row) {
      const ref = {id, sha256:row.sha256};
      store.resolve(ref);
      return ref;
    }
    return store.put(createRecord({id, kind, factory_id:factoryId, payload, refs,
      created_at:new Date(controller.now()).toISOString(), producer:{role, skills:[], models:[]}}));
  });
}

export const artifact = (controller, type, content, refs, role) =>
  retain(controller, 'artifact', {artifact_type:type, content}, refs, role);

export function retainReviewedAssessment(controller, decision, refs) {
  const {store,factoryId} = controller;
  const ref = artifact(controller,'m2_opportunity_assessment',decision,refs);
  store.transaction(() => {
    const previous = store.events({type:'observer_assessment_reviewed'}).findLast(({payload}) =>
      payload.factory_id===factoryId && payload.candidate_id===decision.id);
    if (previous && identity(previous.payload.ref)===identity(ref)) return;
    const id = 'reviewed-observer-assessment/' + digest([factoryId,decision.id,ref,previous?.id??null]);
    store.appendEvent('observer_assessment_reviewed',{factory_id:factoryId,candidate_id:decision.id,ref},{id});
  });
  return ref;
}

export async function prepareAssessmentTarget({controller,config,target}) {
  // The reviewed request can select a declaration in Git. It cannot supply an
  // already trusted author-scope reference or mark a source file writable itself.
  const {author_declaration_ref:ignored, ...reviewed} = target;
  if (reviewed.author_declaration === undefined && reviewed.mutable_paths === undefined) return reviewed;
  const scope = await inspectAuthorChangeScope({factoryPath:config.factoryPath,target:reviewed,
    profile:config.profile,now:controller.now});
  return {...reviewed,author_declaration_ref:artifact(controller,'m2_author_change_scope',scope)};
}

function reviewTargets(review) {
  if (review?.schema !== reviewSchema || !Array.isArray(review.targets) || !review.targets.length) {
    throw new Error('Expected a reviewed M2 opportunity scope and at least one target');
  }
  const targets = new Map();
  for (const target of review.targets) {
    validateReference(target.target_ref);
    const key = identity(target.target_ref);
    if (targets.has(key) || !['cc','planner','verifier'].includes(target.kind) ||
        !named(target.id) || !/^(?:[0-9a-f]{40}|[0-9a-f]{64})$/.test(target.factory_revision) ||
        !Array.isArray(target.paths) || !target.paths.length || !target.paths.every(named) ||
        !Number.isFinite(target.headroom_minimum) || target.headroom_minimum < 0 || target.headroom_minimum > 1 ||
        !Array.isArray(target.mandatory_checks) || !target.mandatory_checks.length ||
        !target.mandatory_checks.every(row => named(row?.test_id) && named(row?.check))) {
      throw new Error('Each distinct approved target needs a version, source paths, headroom minimum and mandatory parent checks');
    }
    targets.set(key, target);
  }
  return targets;
}

export function localSignal(controller, run, signal, target) {
  const authorRef = target.author_declaration_ref;
  const scope = authorRef ? controller.store.resolve(authorRef).payload.content : null;
  const mutablePaths = scope?.mutable_paths ?? [];
  const protectedPaths = [...new Set([...target.paths.filter(file => !mutablePaths.includes(file)),
    ...(scope?.protected_paths ?? [])])];
  const targetRef = retain(controller, 'target', {
    object_id:target.id, scope:'factory', mutable_paths:mutablePaths, protected_paths:protectedPaths,
    effect_class:authorRef ? 'private_development_only' : 'read_only',
    target_kind:target.kind, reviewed_target_ref:target.target_ref, factory_revision:target.factory_revision,
    ...(authorRef ? {author_declaration_ref:authorRef} : {}),
  },authorRef ? [authorRef] : []);
  const profileRef = artifact(controller, 'm2_opportunity_profile', {
    parent_ref:targetRef, headroom_minimum:target.headroom_minimum, mandatory_checks:target.mandatory_checks,
  }, [targetRef]);
  const environmentRef = artifact(controller, 'm2_measurement_environment', {
    hardware:signal.metric.conditions.hardware, environment:signal.environment_ref,
  });
  const evidenceRef = artifact(controller, 'm2_observed_measurement', {
    run_id:run.id, task_id:run.task_id, signal,
  }, [targetRef, environmentRef, profileRef]);
  return {...signal, target_ref:targetRef, target_kind:target.kind, environment_ref:environmentRef,
    profile_ref:profileRef, evidence_refs:[evidenceRef]};
}

function parentPassed(source, required) {
  if (source.report_outcome === 'failed') return false;
  let missing = false;
  for (const {test_id, check} of required) {
    const rows = source.checks.filter(row => row.test_id === test_id && row.check === check);
    if (rows.some(row => row.verdict === 'fail')) return false;
    if (rows.length !== 1 || rows[0].verdict !== 'pass' ||
        source.not_run.some(row => row.test_id === test_id && (!row.arm || row.arm === source.arm))) missing = true;
  }
  return missing ? null : true;
}

export async function reproductionRef(controller, adapter, candidate, target, {inputsRef, guards = [], receiptRef} = {}) {
  const pair = target.reproduction;
  if (!pair) return {ref:null, gap:'No independent reproduction selected in the review'};
  let comparison;
  try {
    validateReference(pair.target_ref);
    if (identity(pair.target_ref) !== identity(target.target_ref)) return {ref:null, gap:'Reproduction selects another target'};
    comparison = await adapter.readComparison(pair, guards);
  }
  catch (error) { return {ref:null, gap:error.message}; }
  const {run, measurement, baseline} = comparison;
  if (receiptRef && identity(measurement.receipt_ref) !== identity(receiptRef)) {
    return {ref:null, gap:'The comparison does not use the incoming observer receipt'};
  }
  const signal = localSignal(controller, run, comparison.signal, target);
  const key = comparisonKey(signal, {...run, environment_ref:signal.environment_ref});
  if (key !== candidate.key || candidate.runs.includes(run.id) || run.id === baseline.run_id) {
    return {ref:null, gap:'Reproduction requires a distinct run with the same parent, baseline and measurement conditions'};
  }
  const inputContent = {
    workload:measurement.metric.conditions.workload, request:measurement.metric.conditions.workload_request,
    run_id:run.id,
  };
  if (inputsRef) {
    try {
      const inputs = controller.store.resolve(inputsRef);
      if (inputs.kind !== 'artifact' || inputs.visibility !== 'development' || inputs.producer.role !== 'controller' ||
          inputs.factory_id !== controller.factoryId || inputs.payload.artifact_type !== 'm2_approved_development_inputs' ||
          canonicalJSON(inputs.payload.content) !== canonicalJSON(inputContent)) {
        return {ref:null, gap:'Reproduction inputs differ from the approved development inputs'};
      }
    } catch (error) { return {ref:null, gap:error.message}; }
  }
  const inputs = inputsRef ?? artifact(controller, 'm2_approved_development_inputs', {
    ...inputContent, evidence_ref:measurement.evidence_ref,
  });
  const higherIsBetter = measurement.metric.direction === 'higher';
  const worse = higherIsBetter ? measurement.metric.value : baseline.metric.value;
  const better = higherIsBetter ? baseline.metric.value : measurement.metric.value;
  const delta = better - worse;
  const guardFailed = comparison.guardResults?.some(row => !row.passed);
  const parent_mandatory_passed = guardFailed ? false : parentPassed(comparison, target.mandatory_checks);
  const ref = artifact(controller, 'rsi_opportunity_reproduction', {
    candidate_id:candidate.id, comparison_key:key, run_id:run.id, parent_ref:candidate.target_ref,
    environment_ref:signal.environment_ref, inputs_ref:inputs, inputs_approved:true,
    symptom_reproduced:delta > 0, headroom:delta > 0 ? delta / better : null,
    parent_mandatory_passed, ...(guards.length ? {numeric_guards:comparison.guardResults} : {}),
    provenance:'normalized_from_observed_lab_report', measurement, baseline,
  }, [candidate.target_ref, signal.environment_ref, inputs, signal.profile_ref, ...signal.evidence_refs], 'lab');
  return {ref, gap:null, symptom_reproduced:delta > 0, parent_mandatory_passed};
}

/** Operator-owned entry point. Writes only the separate RSI controller store. */
export async function assessOpportunities({controller, config, mapRef, review, factoryHome, originHome, observerWorkspace, python,
  receiptRef}) {
  const state = controller.refresh();
  const empty = reason => ({status:'needs_review', reason, inspections:[], assessments:[], opportunities:[], unavailable:[]});
  if (!state.budget || Date.parse(state.budget.expires_at) <= controller.now() ||
      state.budget.autonomy_level_ceiling === 'A0') return empty('An active human budget permitting A1 is required');
  if (!mapRef) return empty('Publish the Factory map with refresh first');
  if (['blocked','stale'].includes(state.readiness.read_runs?.status)) return empty('Refresh the blocked or stale run-reading capability');
  const rawTargets = reviewTargets(review);
  const targets = new Map();
  for (const [key,target] of rawTargets) {
    targets.set(key,await prepareAssessmentTarget({controller,config,target}));
  }
  const adapter = createM2ObservationAdapter({factoryHome, originHome, observerWorkspace, python,
    developmentRunIds:review.development_run_ids, measurementMapping:review.mapping});
  const mapped = new Set(review.mapping.measurements.map(pair => {
    if (!targets.has(identity(pair.target_ref))) throw new Error('Mapped measurement selects a target outside the review');
    return pair.measurement.run_id;
  }));
  const scoped = await adapter.readRuns({finished_only:true, visibility:'development', includeReceiptIdentity:!!receiptRef});
  const runs = [], unavailable = [], targetByLocal = new Map();
  const incomingEvidence = new Set();
  for (const run of scoped.filter(row => mapped.has(row.id))) {
    for (const reason of run.unavailable) unavailable.push({run:run.id, reason});
    for (const {observer_receipt_ref:observerReceipt, ...signal} of run.signals) {
      const target = targets.get(identity(signal.target_ref));
      const local = localSignal(controller, run, signal, target);
      if (receiptRef && observerReceipt && identity(observerReceipt) === identity(receiptRef)) {
        for (const ref of local.evidence_refs) incomingEvidence.add(identity(ref));
      }
      targetByLocal.set(identity(local.target_ref), {target, ref:local.target_ref});
      runs.push({...run, inputs_approved:true, environment_ref:local.environment_ref, signals:[local], unavailable:[]});
    }
  }
  const signalForReadiness = runs.flatMap(run => run.signals).find(signal => !receiptRef ||
    signal.evidence_refs.some(ref => incomingEvidence.has(identity(ref))));
  if (signalForReadiness && state.readiness.read_runs?.status !== 'verified') {
    controller.setReadiness('read_runs', 'verified', {map_ref:mapRef, measurement_ref:signalForReadiness.evidence_refs[0]});
  }
  if (signalForReadiness && state.level === 'A0' && !state.evidenceEpoch) controller.advanceAutonomy('A1', {mapRef});
  const observed = observe(runs, config.profile);
  const candidates = receiptRef ? observed.candidates.filter(candidate =>
    candidate.evidence_refs?.some(ref => incomingEvidence.has(identity(ref)))) : observed.candidates;
  unavailable.push(...observed.unavailable);
  const assessments = [], opportunities = [], inspections = [];
  const costs = {diagnosisCost:review.diagnosis_cost, sessionCost:review.session_cost};
  for (const entry of targetByLocal.values()) {
    if (receiptRef && !candidates.some(candidate => identity(candidate.target_ref) === identity(entry.ref))) continue;
    if (checkOpportunityBudget({...costs, state:controller.status(), now:controller.now()}).status !== 'passed') break;
    const {target} = entry;
    let inspected;
    try {
      inspected = await inspectFactoryRevision({factoryPath:config.factoryPath, revision:target.factory_revision,
        target:{kind:target.kind, id:target.id, paths:target.paths}, profile:config.profile, now:controller.now});
    } catch (error) {
      unavailable.push({target:target.id, reason:error.message});
      continue;
    }
    entry.inspectionRef = artifact(controller, 'm2_read_only_inspection', inspected, [entry.ref, mapRef]);
    inspections.push({target:target.id, revision:inspected.revision, ref:entry.inspectionRef,
      source_status:inspected.source_evidence.status, run_decision:inspected.run_decision.status});
  }
  for (const candidate of candidates) {
    const {target, inspectionRef} = targetByLocal.get(identity(candidate.target_ref));
    if (inspectionRef) candidate.inspection_ref = inspectionRef;
    const reproduction = await reproductionRef(controller, adapter, candidate, target);
    if (reproduction.gap) unavailable.push({candidate:candidate.id, reason:reproduction.gap});
    const {decision, ref} = controller.openObservedOpportunity(candidate, reproduction.ref, costs);
    if (ref) opportunities.push(ref);
    const assessmentRef = retainReviewedAssessment(controller, decision, [
      ...candidate.evidence_refs, candidate.profile_ref, state.budgetRef, ...(candidate.inspection_ref ? [candidate.inspection_ref] : []),
      ...(reproduction.ref ? [reproduction.ref] : []), ...(ref ? [ref] : []),
    ]);
    assessments.push({id:candidate.id, status:decision.status, decision:decision.decision, reason:decision.reason,
      opening:decision.opening, ref, assessment_ref:assessmentRef, inspection_ref:candidate.inspection_ref ?? null});
  }
  return {status:'assessed', assessments, opportunities, inspections, unavailable, reason:observed.reason ??
    (receiptRef && !candidates.length ? 'No recurring adverse comparison includes the incoming observer receipt' : null)};
}
