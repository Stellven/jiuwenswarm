import {pinFactoryContext} from '../../rsi/skills/factory-context.js';
import { sameRef } from '../../rsi/adapters/index.js';
import { ensure } from '../../rsi/core/errors.js';
import { canonicalJSON, createRecord, deepFreeze, digest } from '../../rsi/records/index.js';
import { resolveSessionSkills } from '../../rsi/skills/index.js';
import { checkOpportunityBudget } from '../../rsi/workflow/evidence.js';

const planSchema = 'software-factory-rsi/m2-iteration-plan/1';
const planType = 'm2_iteration_plan';
const authority = 'private_development_screening';
const resources = ['spark_time_h','tokens','model_calls','hidden_loop_queries'];
const zero = Object.fromEntries(resources.map(key => [key,0]));
const pinNames = ['opportunity_ref','parent_ref','profile_ref','environment_ref','reproduction_ref',
  'budget_ref','map_ref','policy_ref','adapter_ref'];
const planFields = [...pinNames,'schema','authority','reproduction_key','base_revision','mutable_paths',
  'deadline','max_attempts','attempt_cost','session_cost','host'];
const closed = new Set(['QUALIFIED','critic_rejected','NO_IMPROVEMENT','INVALID','ERROR','CANCELLED',
  'SECURITY_HALTED','UNEVALUATED_CANDIDATE']);
const terminalPhases = new Set(['candidate','rejected','failed','outcome_unknown']);
const tracePhases = new Set(['proposed','approved','built','submitted','candidate']);
const next = new Map([
  ['reserved','proposing'],['proposing','proposed'],['proposed','reviewing'],['reviewing','approved'],
  ['approved','built'],['built','submitted'],['submitted','candidate'],
]);
const levels = ['A0','A1','A2','A3','A4'];
const named = value => typeof value === 'string' && value.trim().length > 0;
const isObject = value => value && [Object.prototype,null].includes(Object.getPrototypeOf(value));
const snapshot = value => deepFreeze(structuredClone(value));
const jsonEqual = (left,right) => canonicalJSON(left) === canonicalJSON(right);
const hasRef = (record,ref) => record.refs.some(pin => sameRef(pin,ref));
const adjacent = (path,root) => path === root || path.startsWith(root + '/');

// Screening takes explicit repo-relative regular files. Protect Windows path
// aliases as well as POSIX traversal before the isolated builder sees them.
export function iterationPath(path) {
  ensure(typeof path === 'string' && path.length > 0 && path.length <= 1024,
    'PROTECTED_PATH','An explicit source path is required');
  ensure(path.split('/').every(part => /^[A-Za-z0-9_.@+-]+$/.test(part) &&
    !part.endsWith('.') && !/^(?:CON|PRN|AUX|NUL|COM[0-9]|LPT[0-9])(?:\.|$)/i.test(part) &&
    !['.git','.gitmodules','.gitattributes','.github','.codex','.agents','.aws'].includes(part.toLowerCase())),
  'PROTECTED_PATH','Unsafe or protected source path');
  return path.toLowerCase();
}

function fixedPath(path) {
  return ['packages/software-factory-rsi','jiuwenswarm/research_contracts','tests','docs/governance','deploy']
    .some(root => adjacent(path,root)) ||
    path.split('/').some(part => /^(?:verifiers?|referees?|critics?|checks?|graders?|judges?|fixtures?|benchmarks?|tests?)(?:[._-]|$)/.test(part)) ||
    /(?:^|\/)(?:dockerfile(?:[._-]|$)|makefile$|pyproject\.toml$|package(?:-lock)?\.json$|rsi-change-scope\.json$|.*\.lock$)/.test(path);
}

function visible(controller,ref,kind,type) {
  const record = controller.store.resolve(ref);
  ensure(record.factory_id === controller.factoryId && record.visibility === 'development' &&
    (!kind || record.kind === kind) && (!type || record.payload.artifact_type === type),
  'INVALID_ITERATION_PIN','Expected an exact development record owned by this Factory');
  return record;
}

function validateHost(value) {
  ensure(isObject(value) && Object.keys(value).length,'INVALID_ITERATION_PLAN','Pinned host settings are required');
  canonicalJSON(value);
  function publicSettings(entry) {
    if (typeof entry === 'string') {
      ensure(!/-----BEGIN [^-]+PRIVATE KEY-----|https?:\/\/[^/\s]+@/i.test(entry),
        'INVALID_ITERATION_PLAN','Host settings must not contain credentials');
    } else if (Array.isArray(entry)) entry.forEach(publicSettings);
    else if (entry && typeof entry === 'object') {
      for (const [key,child] of Object.entries(entry)) {
        ensure(!/(?:^|[_-])(?:api[_-]?key|access[_-]?token|auth[_-]?token|bearer|secret|password|credential|credentials|authorization|private[_-]?key)(?:$|[_-])/i.test(key),
          'INVALID_ITERATION_PLAN','Host settings must not contain credentials');
        publicSettings(child);
      }
    }
  }
  publicSettings(value);
}

function validatePlan(plan) {
  ensure(isObject(plan) && Object.keys(plan).length === planFields.length &&
    planFields.every(key => Object.hasOwn(plan,key)) && plan.schema === planSchema && plan.authority === authority &&
    named(plan.reproduction_key) && /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/.test(plan.base_revision) &&
    typeof plan.deadline === 'string' && Number.isFinite(Date.parse(plan.deadline)) &&
    Number.isSafeInteger(plan.max_attempts) && plan.max_attempts > 0,
  'INVALID_ITERATION_PLAN','Expected a private development screening plan with fixed pins, limits and deadline');
  validateHost(plan.host);
  const costs = [plan.attempt_cost,plan.session_cost];
  ensure(costs.every(cost => isObject(cost) && Object.keys(cost).length === resources.length &&
    resources.every(key => Object.hasOwn(cost,key) && Number.isFinite(cost[key]) && cost[key] >= 0 &&
      (key === 'spark_time_h' || Number.isSafeInteger(cost[key]))) && cost.hidden_loop_queries === 0) &&
    plan.attempt_cost.model_calls >= 2 && plan.attempt_cost.tokens > 0 && plan.attempt_cost.spark_time_h > 0 &&
    resources.every(key => plan.attempt_cost[key] <= plan.session_cost[key]),
  'INVALID_ITERATION_COST','Finite development cost limits must cover an attempt and allow zero hidden queries');
}

function authorPaths(controller,record,paths) {
  const parent = record.payload;
  ensure(parent.author_declaration_ref,'PROTECTED_PATH','The observed target is read-only without verified author permissions');
  const declaration = visible(controller,parent.author_declaration_ref,'artifact','m2_author_change_scope');
  const scope = declaration.payload.content;
  ensure(record.producer.role === 'controller' && declaration.producer.role === 'controller' &&
    hasRef(record,parent.author_declaration_ref) && scope?.object_id === parent.object_id &&
    scope.target_kind === parent.target_kind && scope.factory_revision === parent.factory_revision &&
    /^[a-f0-9]{64}$/.test(scope.sha256) && Array.isArray(scope.files) && Array.isArray(scope.protected_paths) &&
    Array.isArray(scope.mutable_paths) && Array.isArray(parent.mutable_paths) && Array.isArray(parent.protected_paths) &&
    Array.isArray(paths) && paths.length,
  'PROTECTED_PATH','Parent needs verified author-permitted mutable paths at the exact Factory revision');
  const author = new Set(scope.mutable_paths);
  const mutable = new Set(parent.mutable_paths);
  const protectedPaths = [...parent.protected_paths,...scope.protected_paths].map(iterationPath);
  const declarationPath = iterationPath(scope.path);
  const keys = paths.map(iterationPath);
  ensure(new Set(keys).size === keys.length && paths.every((path,index) => {
    const key = keys[index];
    return author.has(path) && mutable.has(path) && key !== declarationPath && !fixedPath(key) &&
      scope.files.some(blob => blob.path === path && /^[a-f0-9]{64}$/.test(blob.sha256)) &&
      !protectedPaths.some(root => adjacent(key,root) || adjacent(root,key));
  }),'PROTECTED_PATH','Screening paths must be an exact subset of author-permitted, unprotected source files');
}

function resolvePins(controller,state,plan) {
  const parent = visible(controller,plan.parent_ref,'target');
  ensure(parent.payload.scope === 'factory' && ['cc','planner'].includes(parent.payload.target_kind) &&
    parent.payload.factory_revision === plan.base_revision,
  'INVALID_ITERATION_PIN','Screening requires one eligible CC or Planner at its exact observed Factory revision');
  authorPaths(controller,parent,plan.mutable_paths);
  ensure(parent.payload.effect_class === 'private_development_only',
    'INVALID_ITERATION_PIN','The author-scoped record must be restricted to private development screening');
  const profile = visible(controller,plan.profile_ref,'artifact','m2_opportunity_profile');
  ensure(sameRef(profile.payload.content.parent_ref,plan.parent_ref) && hasRef(profile,plan.parent_ref),
    'INVALID_ITERATION_PIN','Development profile must pin the exact parent');
  visible(controller,plan.environment_ref,'artifact','m2_measurement_environment');
  visible(controller,plan.map_ref,'factory_map_snapshot');
  const policy = visible(controller,plan.policy_ref,'artifact','policy');
  const adapter = visible(controller,plan.adapter_ref,'artifact','adapter');
  const budget = visible(controller,plan.budget_ref,'budget');
  ensure(policy.producer.role === 'controller' && adapter.producer.role === 'controller' &&
    budget.producer.role === 'human','INVALID_ITERATION_PIN','Policy and adapter must be host records and the budget must be human granted');

  const opening = visible(controller,plan.opportunity_ref,'opportunity');
  const candidate = opening.payload;
  const index = state.opportunityOpenings?.[candidate.id];
  const proof = controller.readOpportunityReproduction(plan.reproduction_ref);
  const gate = candidate.opening;
  ensure(opening.producer.role === 'controller' && candidate.status === 'open' &&
    ['recurrence','reproduction','headroom','parent_sound','budget'].every(name => gate?.[name]?.status === 'passed') &&
    sameRef(index?.ref,plan.opportunity_ref) && sameRef(index?.reproductionRef,plan.reproduction_ref) &&
    sameRef(candidate.target_ref,plan.parent_ref) && sameRef(candidate.profile_ref,plan.profile_ref) &&
    sameRef(candidate.environment_ref,plan.environment_ref) &&
    sameRef(gate.reproduction.evidence_ref,plan.reproduction_ref) &&
    [plan.parent_ref,plan.profile_ref,plan.environment_ref,plan.reproduction_ref,gate.budget.budget_ref]
      .every(ref => hasRef(opening,ref)) &&
    proof?.payload.candidate_id === candidate.id && proof.payload.comparison_key === candidate.key &&
    proof.payload.inputs_approved === true && proof.payload.symptom_reproduced === true &&
    proof.payload.parent_mandatory_passed === true && sameRef(proof.payload.parent_ref,plan.parent_ref) &&
    sameRef(proof.payload.environment_ref,plan.environment_ref),
  'ITERATION_OPPORTUNITY_REQUIRED','The exact controller-opened opportunity with all five passed gates is required');
  ensure(visible(controller,gate.budget.budget_ref,'budget').producer.role === 'human',
    'INVALID_ITERATION_PIN','Opening budget must be human granted');
  const operation = Object.hasOwn(state.operations,plan.reproduction_key) ? state.operations[plan.reproduction_key] : null;
  const diagnosis = operation && state.sessions[operation.sessionId];
  const reproductionPlanRef = operation?.request.args?.plan_ref;
  ensure(operation?.workerManaged && operation.key.startsWith('m2-reproduction/') &&
    operation.operation === 'submit_lab_experiment' && operation.status === 'completed' &&
    diagnosis?.diagnostic === true && diagnosis.result?.status === 'opened' &&
    sameRef(diagnosis.result.opportunity_ref,plan.opportunity_ref) &&
    sameRef(diagnosis.result.reproduction_ref,plan.reproduction_ref) &&
    sameRef(diagnosis.mapRef,plan.map_ref) && sameRef(diagnosis.policyRef,plan.policy_ref) &&
    sameRef(diagnosis.adapterRef,plan.adapter_ref),
  'ITERATION_REPRODUCTION_REQUIRED','The durable PR06 Lab operation must have opened the exact opportunity under the pinned map, policy and adapter');
  const reproductionPlan = visible(controller,reproductionPlanRef,'artifact','m2_reproduction_plan').payload.content;
  ensure(sameRef(reproductionPlan.parent_ref,plan.parent_ref) && sameRef(reproductionPlan.profile_ref,plan.profile_ref) &&
    sameRef(reproductionPlan.environment_ref,plan.environment_ref) &&
    sameRef(reproductionPlan.inputs_ref,proof.payload.inputs_ref) &&
    reproductionPlan.producer?.run_id === proof.payload.run_id,
  'ITERATION_REPRODUCTION_REQUIRED','PR06 proof must match the durable independent development producer plan');
  const skills = resolveSessionSkills(controller.store,diagnosis.improverRefs,controller.factoryId);
  ensure(skills['make-change'] && skills.critic,'UNFROZEN_SESSION','PR06 must pin the proposer and independent critic skills');
  return {parent:parent.payload,profile:profile.payload.content,candidate,reproductionPlanRef,improverRefs:diagnosis.improverRefs};
}

function activeAuthority(controller,state,plan) {
  const budget = state.budget;
  const now = controller.now();
  ensure(budget && sameRef(state.budgetRef,plan.budget_ref),'BUDGET_REQUIRED','The pinned human budget must still be current');
  ensure(!budget.model_budget_mode,'INVALID_ITERATION_COST','Private screening requires a prepaid upper-bound budget');
  ensure(Date.parse(budget.expires_at) > now,'BUDGET_EXPIRED','The human budget has expired');
  ensure(levels.indexOf(state.level) >= 1 && levels.indexOf(budget.autonomy_level_ceiling) >= 2,
    'AUTONOMY_REQUIRED','Private screening needs verified A1 and an explicit human budget ceiling of A2 or higher');
  ensure(Date.parse(plan.deadline) > now && Date.parse(plan.deadline) <= Date.parse(budget.expires_at),
    'DEADLINE_EXCEEDED','The private screening deadline must be live and inside the human budget');
  const published = controller.store.events({type:'map_published'}).map(event => event.payload.ref)
    .findLast(ref => controller.store.resolve(ref).factory_id === controller.factoryId);
  const read = state.readiness.read_runs;
  const lab = state.readiness.submit_lab_experiment;
  ensure(sameRef(published,plan.map_ref) && read?.status === 'verified' &&
    sameRef(read.evidence?.map_ref,plan.map_ref) && lab?.status === 'verified' &&
    sameRef(lab.evidence?.map_ref,plan.map_ref) && sameRef(lab.evidence?.adapter_ref,plan.adapter_ref) &&
    sameRef(lab.evidence?.environment_ref,plan.environment_ref),
  'OPERATION_UNVERIFIED','Private screening requires the current verified development read and Lab bindings');
}

export function approveIterationPlan({controller,plan}) {
  validatePlan(plan);
  const id = 'm2-iteration-plan/' + digest([controller.factoryId,plan]);
  return controller.store.transaction(() => {
    const retained = controller.store.db.prepare('SELECT sha256 FROM records WHERE id=?').get(id);
    if (retained) {
      const ref = {id,sha256:retained.sha256};
      loadIterationPlan({controller,planRef:ref});
      return snapshot(ref);
    }
    const state = controller.refresh();
    const pins = resolvePins(controller,state,plan);
    activeAuthority(controller,state,plan);
    const refs = [...pinNames.map(key => plan[key]),pins.reproductionPlanRef];
    const ref = controller.store.put(createRecord({id,kind:'artifact',factory_id:controller.factoryId,
      created_at:new Date(controller.now()).toISOString(),producer:{role:'human',skills:[],models:[]},refs,
      payload:{artifact_type:planType,content:plan}}));
    controller.store.appendEvent('iteration_plan_approved',{factory_id:controller.factoryId,plan_ref:ref,
      evidence_epoch:state.evidenceEpoch ?? null},
      {id:id + '/approved'});
    return ref;
  });
}

export function loadIterationPlan({controller,planRef}) {
  const record = visible(controller,planRef,'artifact',planType);
  const plan = record.payload.content;
  validatePlan(plan);
  ensure(record.producer.role === 'human' && record.id === 'm2-iteration-plan/' + digest([controller.factoryId,plan]) &&
    pinNames.every(key => hasRef(record,plan[key])) &&
    approvalEvent(controller,planRef),
  'ITERATION_APPROVAL_REQUIRED','The trusted host must retain the one approved scope with all exact pins');
  return plan;
}

function approvalEvent(controller,planRef) {
  return controller.store.events({type:'iteration_plan_approved'}).find(event =>
    event.payload.factory_id === controller.factoryId && sameRef(event.payload.plan_ref,planRef));
}

function verifyApprovalEpoch(controller,state,planRef) {
  ensure(approvalEvent(controller,planRef)?.payload.evidence_epoch === (state.evidenceEpoch ?? null),
    'ITERATION_STOPPED','Current controller authority no longer matches the session approval');
}

function sessionFor(state,id) {
  const result = Object.hasOwn(state.sessions,id) ? state.sessions[id] : null;
  ensure(result?.iteration,'UNKNOWN_ITERATION','No private screening session owns this id');
  return result;
}

export function getIterationSession({controller,sessionId}) {
  return sessionFor(controller.refresh(),sessionId);
}

export function listIterationSessions(controller) {
  return Object.values(controller.refresh().sessions).filter(session => session.iteration);
}

export function openIterationSession({controller,planRef}) {
  const plan = loadIterationPlan({controller,planRef});
  const id = 'm2-iteration/' + digest([controller.factoryId,plan.opportunity_ref]);
  const state = controller.refresh();
  const existing = state.sessions[id];
  if (existing) {
    ensure(sameRef(existing.iteration?.planRef,planRef),'ITERATION_APPROVAL_CONFLICT','One approved scope already owns this opportunity');
    return existing;
  }
  const {parent,profile,candidate,reproductionPlanRef,improverRefs} = resolvePins(controller,state,plan);
  ensure(hasRef(visible(controller,planRef,'artifact',planType),reproductionPlanRef),
    'ITERATION_APPROVAL_REQUIRED','The approved scope must reference the verified PR06 producer plan');
  activeAuthority(controller,state,plan);
  verifyApprovalEpoch(controller,state,planRef);
  const available = checkOpportunityBudget({state,now:controller.now(),diagnosisCost:zero,sessionCost:plan.session_cost});
  ensure(available.status === 'passed','BUDGET_EXHAUSTED',available.reason);
  const judges = parent.judge_ids ?? [];
  const objectId = parent.object_id;
  ensure(!Object.values(state.sessions).some(session => !closed.has(session.status) &&
    (session.objectId === objectId || session.judges?.includes(objectId) || judges.includes(session.objectId))),
  'OVERLAPPING_TARGET_JUDGE','A current session already owns this object or its judge');
  const session = {id,factoryContextRef:pinFactoryContext(controller),scope:'factory',status:'iterating',standing:null,paused:false,eligibleForAutonomy:false,
    targetRef:plan.parent_ref,profileRef:plan.profile_ref,mapRef:plan.map_ref,policyRef:plan.policy_ref,
    adapterRef:plan.adapter_ref,budgetRef:plan.budget_ref,opportunityRef:plan.opportunity_ref,planRef,
    improverRefs,target:parent,profile,objectId,judges,symptom:candidate.symptom,
    startedAt:new Date(controller.now()).toISOString(),spent:{...zero},attempts:[],
    iteration:{planRef,reproductionPlanRef,authority}};
  return controller._commit(() => {
    controller.state.sessions[id] = structuredClone(session);
    controller.store.appendEvent('iteration_session_opened',{factory_id:controller.factoryId,session_id:id,
      plan_ref:planRef,opportunity_ref:plan.opportunity_ref,reproduction_plan_ref:reproductionPlanRef},{id});
    return snapshot(session);
  });
}

export function verifyIterationAuthority({controller,sessionId}) {
  const state = controller.refresh();
  const session = sessionFor(state,sessionId);
  ensure(session.status === 'iterating' && !session.paused,'ITERATION_STOPPED','Private screening session is closed or paused');
  const plan = loadIterationPlan({controller,planRef:session.iteration.planRef});
  activeAuthority(controller,state,plan);
  verifyApprovalEpoch(controller,state,session.iteration.planRef);
  resolvePins(controller,state,plan);
  return session;
}

export function verifyIterationPaths({controller,sessionId,paths}) {
  const session = verifyIterationAuthority({controller,sessionId});
  const plan = loadIterationPlan({controller,planRef:session.iteration.planRef});
  ensure(Array.isArray(paths) && paths.length && new Set(paths).size === paths.length &&
    paths.every(path => plan.mutable_paths.includes(path)),
  'PROTECTED_PATH','Patch contains a path outside the approved exact file list');
  paths.forEach(iterationPath);
}

export function reserveIterationAttempt({controller,sessionId,number}) {
  ensure(Number.isSafeInteger(number) && number > 0,'INVALID_ITERATION_ATTEMPT','Positive attempt number required');
  const current = getIterationSession({controller,sessionId});
  const existing = current.attempts[number-1];
  if (existing) return existing;
  const session = verifyIterationAuthority({controller,sessionId});
  const plan = loadIterationPlan({controller,planRef:session.iteration.planRef});
  ensure(number === session.attempts.length + 1,'INVALID_ITERATION_ATTEMPT','Attempt numbers must advance one at a time');
  const previous = session.attempts.at(-1);
  ensure(!previous || (terminalPhases.has(previous.phase) && previous.phase !== 'outcome_unknown'),
    'ITERATION_ATTEMPT_PENDING','Complete the current attempt or resolve its unknown outcome before new work');
  ensure(number <= plan.max_attempts && resources.every(key =>
    session.spent[key] + plan.attempt_cost[key] <= plan.session_cost[key]),
  'ITERATION_LIMIT','The approved attempt or aggregate session cost limit has been reached');
  const id = sessionId + '/attempt/' + number;
  return controller._commit(() => {
    const active = controller.state.sessions[sessionId];
    controller._reserve(active,plan.attempt_cost);
    const attempt = {id,number,phase:'reserved',cost:structuredClone(plan.attempt_cost),history:[],
      reserved_at:new Date(controller.now()).toISOString()};
    active.attempts.push(attempt);
    controller.store.appendEvent('iteration_attempt_reserved',{factory_id:controller.factoryId,session_id:sessionId,
      plan_ref:session.iteration.planRef,budget_ref:session.budgetRef,...attempt},{id});
    return snapshot(attempt);
  });
}

function trace(controller,refs,result) {
  ensure(Array.isArray(refs) && isObject(result),'INVALID_ITERATION_TRACE','Expected development trace references and a result object');
  refs.forEach(ref => visible(controller,ref));
  canonicalJSON(result);
}

function appendPhase(controller,session,attempt,change) {
  const recorded = {...structuredClone(change),recorded_at:new Date(controller.now()).toISOString()};
  attempt.phase = change.to;
  attempt.history.push(recorded);
  controller.store.appendEvent('iteration_attempt_phase',{factory_id:controller.factoryId,session_id:session.id,
    attempt_id:attempt.id,plan_ref:session.iteration.planRef,...recorded},{id:attempt.id + '/' + change.to});
}

export function recordIterationPhase({controller,sessionId,number,from,to,refs=[],result={}}) {
  const session = getIterationSession({controller,sessionId});
  const attempt = session.attempts[number-1];
  ensure(attempt && attempt.number === number,'INVALID_ITERATION_ATTEMPT','Reserve an exact attempt before recording a phase');
  trace(controller,refs,result);
  if (tracePhases.has(to)) ensure(refs.some(ref => sameRef(ref,result.ref)),
    'INVALID_ITERATION_TRACE','A successful phase requires its exact immutable evidence reference');
  const change = {from,to,refs,result};
  const prior = attempt.history.find(entry => entry.to === to);
  if (prior) {
    const {recorded_at,...recorded} = prior;
    ensure(jsonEqual(recorded,change),'ITERATION_PHASE_CONFLICT','Same phase was already recorded with a different result');
    return snapshot({...attempt,applied:false});
  }
  ensure(session.status === 'iterating' && attempt.phase === from && !terminalPhases.has(from) &&
    (next.get(from) === to || ['rejected','failed','outcome_unknown'].includes(to)),
  'ITERATION_PHASE_CONFLICT','The durable attempt cannot take this phase transition');
  if (['proposing','reviewing'].includes(to)) verifyIterationAuthority({controller,sessionId});
  return controller._commit(() => {
    const current = controller.state.sessions[sessionId];
    const active = current.attempts[number-1];
    ensure(current.status === 'iterating' && active?.phase === from,
      'ITERATION_PHASE_CONFLICT','The durable attempt already advanced');
    appendPhase(controller,current,active,change);
    return snapshot({...active,applied:true});
  });
}

export function finishIterationSession({controller,sessionId,outcome,refs=[],result={}}) {
  const session = getIterationSession({controller,sessionId});
  trace(controller,refs,result);
  const terminal = {outcome,refs,result};
  if (session.iteration.terminal) {
    ensure(jsonEqual(session.iteration.terminal,terminal),'ITERATION_TERMINAL_CONFLICT','Different terminal outcome already retained');
    return session;
  }
  const last = session.attempts.at(-1);
  const pending = last && !terminalPhases.has(last.phase);
  const interrupted = ['ERROR','CANCELLED','INVALID','SECURITY_HALTED'].includes(outcome);
  ensure(['UNEVALUATED_CANDIDATE','NO_IMPROVEMENT','ERROR','CANCELLED','INVALID','SECURITY_HALTED'].includes(outcome) &&
    (outcome !== 'UNEVALUATED_CANDIDATE' || session.attempts.some(attempt => attempt.phase === 'candidate')) &&
    (!pending || (interrupted && named(result.reason))),
  'ITERATION_TERMINAL_CONFLICT','Finish requires screening evidence or an explicit reason for interrupted work');
  return controller._commit(() => {
    const active = controller.state.sessions[sessionId];
    if (pending) {
      const attempt = active.attempts.at(-1);
      const to = ['reserved','proposed'].includes(attempt.phase) ? 'failed' : 'outcome_unknown';
      appendPhase(controller,active,attempt,{from:attempt.phase,to,refs,result});
    }
    active.status = outcome;
    active.closedAt = new Date(controller.now()).toISOString();
    active.iteration.terminal = structuredClone(terminal);
    active.result = structuredClone(result);
    controller.store.appendEvent('iteration_session_terminal',{factory_id:controller.factoryId,session_id:sessionId,
      plan_ref:session.iteration.planRef,...terminal},{id:sessionId + '/terminal'});
    if (outcome === 'SECURITY_HALTED') controller._drop(result.reason ?? outcome);
    return snapshot(active);
  });
}
