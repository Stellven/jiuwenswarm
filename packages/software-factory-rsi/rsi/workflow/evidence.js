import { createHash } from 'node:crypto';
import { canonicalJSON, digest } from '../records/index.js';
const value = m => m?.status==='measured' && Number.isFinite(m.value) ? m.value : null;
const named = value => typeof value === 'string' && value.trim().length > 0;
const exactRef = ref => named(ref?.id) && /^[a-f0-9]{64}$/.test(ref.sha256);
const refIdentity = ({id, sha256}) => ({id, sha256});
const sameRef = (a, b) => exactRef(a) && exactRef(b) && a.id === b.id && a.sha256 === b.sha256;
const conditions = ['workload', 'protocol', 'hardware', 'model'];
const semantics = ['quantity', 'unit', 'boundary', 'aggregation', 'direction'];
const conditionKnown = entry => named(entry) || Number.isFinite(entry) ||
  (entry && typeof entry === 'object' &&
    (Object.hasOwn(entry,'sha256') ? exactRef(entry) : Object.values(entry).some(conditionKnown)));
const completeConditions = metric => conditions.every(key => conditionKnown(metric?.conditions?.[key]));
const sorted = values => [...new Set(values)].sort();

/** Identity of one comparable target, symptom, measurement and baseline. */
export function comparisonKey(signal, run) {
  const {metric, baseline} = signal;
  const environment = signal.environment_ref ?? run.environment_ref;
  if (value(metric) === null || value(baseline) === null || !completeConditions(metric) || !completeConditions(baseline) ||
      !exactRef(signal.target_ref) || !exactRef(environment) || !named(signal.symptom) ||
      !semantics.every(key => named(metric[key]) && metric[key] === baseline[key]) ||
      !['higher','lower'].includes(metric.direction) ||
      (metric.aggregation === 'rate' && ![metric,baseline].every(item => Number.isSafeInteger(item.denominator) && item.denominator > 0)) ||
      !['baseline_ref','parent_execution_ref','conditions_ref','profile_ref'].every(name => signal[name] == null || exactRef(signal[name])) ||
      canonicalJSON(metric.conditions) !== canonicalJSON(baseline.conditions)) return null;
  return canonicalJSON([refIdentity(signal.target_ref),refIdentity(environment),
    signal.parent_execution_ref ? refIdentity(signal.parent_execution_ref) : null,
    signal.conditions_ref ? refIdentity(signal.conditions_ref) : null,
    signal.profile_ref ? refIdentity(signal.profile_ref) : null,
    signal.symptom,...semantics.map(field => metric[field]),metric.conditions,baseline.value,
    signal.baseline_ref ? refIdentity(signal.baseline_ref) : null]);
}

/** Canonical finished-run observations are supplied by a reviewed adapter. */
export function observe(runs, profile) {
  const groups = new Map(), unavailable = [], tasksByRun = new Map();
  for (const run of runs) {
    if (run?.status !== 'finished' || run.inputs_approved === false || run.visibility !== 'development') continue;
    const note = (reason, status = 'unavailable') => unavailable.push({run:run.id ?? null,status,reason});
    const runGaps = (run.unavailable ?? []).filter(named);
    runGaps.forEach(reason => note(reason));
    if (!run.signals?.length && !runGaps.length) note('No canonical signals supplied for this finished run');
    if (!run.signals?.length) continue;
    if (run.inputs_approved !== true || !named(run.id) || !named(run.task_id)) {
      note('Approved development visibility and exact run and task identities are required');
      continue;
    }
    const tasks = tasksByRun.get(run.id) ?? new Set();
    tasks.add(run.task_id);
    tasksByRun.set(run.id, tasks);
    for (const signal of run.signals) {
      if (signal.target_kind === 'verifier') {
        note('Verifier opportunities require confirmed memory, a Verifier request or human escalation');
        continue;
      }
      const {metric, baseline} = signal;
      const environment = signal.environment_ref ?? run.environment_ref;
      if (value(metric) === null || value(baseline) === null || !exactRef(environment) ||
          !exactRef(signal.target_ref) || !named(signal.symptom) ||
          !completeConditions(metric) || !completeConditions(baseline)) {
        note('Measured symptom and baseline, comparable conditions, exact target and frozen environment are required');
        continue;
      }
      const key = comparisonKey(signal,run);
      if (!key) {
        note('Metric and baseline semantics or conditions do not match', 'invalid');
        continue;
      }
      const adverse = metric.direction === 'higher' ? metric.value < baseline.value : metric.value > baseline.value;
      if (!adverse) continue;
      const target_ref = refIdentity(signal.target_ref), environment_ref = refIdentity(environment);
      const baseline_ref = signal.baseline_ref ? refIdentity(signal.baseline_ref) : null;
      const group = groups.get(key) ?? {key,target_ref,environment_ref,symptom:signal.symptom,baseline_ref,
        parent_execution_ref:signal.parent_execution_ref ? refIdentity(signal.parent_execution_ref) : null,
        ...(signal.profile_ref ? {profile_ref:refIdentity(signal.profile_ref)} : {}),
        conditions_ref:signal.conditions_ref ? refIdentity(signal.conditions_ref) : null,observations:[]};
      group.observations.push({run:run.id, metric, baseline, evidence_refs:(signal.evidence_refs ?? []).filter(exactRef).map(refIdentity)});
      groups.set(key, group);
    }
  }
  const conflicting = [...tasksByRun].filter(([, tasks]) => tasks.size !== 1).map(([id]) => id);
  for (const id of conflicting) unavailable.push({run:id,status:'invalid',reason:'One run reports conflicting task identities'});
  const candidates = [];
  for (const [key, {observations, ...group}] of groups) {
    const comparable = observations.filter(item => tasksByRun.get(item.run).size === 1);
    const runs = sorted(comparable.map(item => item.run));
    const tasks = sorted(runs.flatMap(id => [...tasksByRun.get(id)]));
    if (runs.length < profile.opportunity.min_runs || tasks.length < profile.opportunity.min_distinct_tasks) continue;
    const first = comparable.map(canonicalJSON).sort()[0];
    const {metric, baseline} = JSON.parse(first);
    const evidence_refs = sorted(comparable.flatMap(item => item.evidence_refs.map(canonicalJSON))).map(JSON.parse);
    candidates.push({...group,id:`opportunity/${digest(key)}`,metric,baseline,runs,tasks,evidence_refs,
      status:'candidate',trigger:'rsi_selected',attribution:null});
  }
  candidates.sort((a,b) => a.id.localeCompare(b.id));
  return {candidates,opportunities:[],unavailable,reason:candidates.length ? null : unavailable.length
    ? 'Observation mapping incomplete; recurring comparable symptoms cannot be assessed from the available runs'
    : 'No recurring comparable symptom meets the configured run and task thresholds'};
}

const resources = ['spark_time_h','tokens','model_calls','hidden_loop_queries'];
const levels = ['A0','A1','A2','A3','A4'];
const terminal = new Set(['QUALIFIED','critic_rejected','NO_IMPROVEMENT','INVALID','ERROR','CANCELLED','SECURITY_HALTED','UNEVALUATED_CANDIDATE']);
const passed = details => ({status:'passed',reason:null,...details});
const failed = reason => ({status:'failed',reason});
const unavailable = reason => ({status:'unavailable',reason});
const costBound = (key, amount) => Number.isFinite(amount) && amount >= 0 &&
  (key === 'spark_time_h' || Number.isSafeInteger(amount));

/** Pass read-only controller accounting and a cost plan from the trusted host. */
export function checkOpportunityBudget({state, now, diagnosisCost, sessionCost, sessionId} = {}) {
  const grant = state?.budget;
  if (!grant || !exactRef(state.budgetRef)) return unavailable('An active human budget is required');
  if (!Number.isFinite(now) || !(Date.parse(grant.expires_at) > now)) return unavailable('The human budget is expired or has no verified deadline');
  const effectiveLevel = Math.min(levels.indexOf(state.level),levels.indexOf(grant.autonomy_level_ceiling));
  if (effectiveLevel < 1) {
    return unavailable('The current autonomy and human ceiling must allow A1 observation and diagnosis');
  }
  if (!state.sessions || !Number.isSafeInteger(grant.concurrent_sessions) ||
      Object.values(state.sessions).filter(session => !terminal.has(session.status) && session.id !== sessionId).length >= grant.concurrent_sessions) {
    return unavailable('The human budget has no available session slot');
  }
  if (Object.values(state.modelInvocations ?? {}).some(invocation => ['intent','outcome_unknown'].includes(invocation.status))) {
    return unavailable('An outstanding model invocation must be resolved before new spending');
  }
  if (!resources.every(key => costBound(key, diagnosisCost?.[key]) && costBound(key, sessionCost?.[key]))) {
    return unavailable('Explicit bounded costs for diagnosis and the session are required');
  }
  if (!Number.isFinite(grant.improver_share) || grant.improver_share < 0 || grant.improver_share > 1) {
    return unavailable('The factory budget partition is unavailable');
  }
  for (const key of resources) {
    const total = key === 'hidden_loop_queries' ? grant.hidden_loop_queries?.lifetime : grant[key];
    const spent = grant.spent?.[key], factory = grant.partitions?.factory?.[key];
    const required = diagnosisCost[key] + sessionCost[key];
    // Codex calls are counted by the receipt path. An ordinary plan cannot spend this counter.
    if (grant.budget_unit === 'codex_tokens' && key === 'model_calls' && required === 0) continue;
    if (![total,spent,factory,required].every(amount => costBound(key,amount))) {
      return unavailable(`The ${key} budget balance is unavailable`);
    }
    if (spent + required > total || factory + required > total * (1 - grant.improver_share)) {
      return unavailable(`The remaining ${key} budget cannot cover diagnosis and the session`);
    }
  }
  const limit = grant.hidden_loop_queries.per_session, lifetime = state.lifetimeQueries;
  const active = sessionId ? state.sessions[sessionId] : null;
  if (!costBound('hidden_loop_queries',limit) || !costBound('hidden_loop_queries',lifetime) ||
      (active?.spent?.hidden_loop_queries ?? 0) + diagnosisCost.hidden_loop_queries > limit || sessionCost.hidden_loop_queries > limit ||
      lifetime + diagnosisCost.hidden_loop_queries + sessionCost.hidden_loop_queries > grant.hidden_loop_queries.lifetime) {
    return unavailable('The human budget cannot cover the hidden-query limits');
  }
  return passed({budget_ref:refIdentity(state.budgetRef),autonomy_level:levels[effectiveLevel],diagnosis_cost:diagnosisCost,session_cost:sessionCost});
}

/** Reproduction is a resolved development record from the trusted evidence boundary. */
export function evaluateOpportunity(candidate, {reproduction, budget, headroomMinimum} = {}, profile) {
  const runs = new Set(candidate.runs?.filter(named)), tasks = new Set(candidate.tasks?.filter(named));
  const {min_runs, min_distinct_tasks} = profile.opportunity;
  const headroom_minimum = headroomMinimum ?? profile.opportunity.headroom_minimum;
  const key = comparisonKey(candidate,candidate);
  const recurrence = key && candidate.key === key && candidate.id === `opportunity/${digest(key)}` &&
    candidate.trigger === 'rsi_selected' && runs.size >= min_runs && tasks.size >= min_distinct_tasks && tasks.size <= runs.size
    ? passed({runs:runs.size,tasks:tasks.size})
    : failed('The comparable run and task thresholds are not met');
  const r = reproduction?.payload;
  const trusted = exactRef(reproduction?.ref) && ['lab','referee','custodian'].includes(reproduction.producer?.role) &&
    reproduction.visibility === 'development' && r?.candidate_id === candidate.id &&
    named(candidate.key) && r.comparison_key === candidate.key &&
    sameRef(r.parent_ref,candidate.target_ref) && sameRef(r.environment_ref,candidate.environment_ref) &&
    r.inputs_approved === true && exactRef(r.inputs_ref) && named(r.run_id) && !runs.has(r.run_id);
  const reproduced = !trusted || typeof r.symptom_reproduced !== 'boolean'
    ? unavailable('Independent reproduction on approved visible inputs with the exact parent and frozen environment is required')
    : r.symptom_reproduced
      ? passed({evidence_ref:refIdentity(reproduction.ref),inputs_ref:refIdentity(r.inputs_ref),run_id:r.run_id})
      : failed('The symptom did not reproduce');
  const measured = reproduced.status === 'passed' && Number.isFinite(r.headroom) && r.headroom >= 0 && r.headroom <= 1;
  const headroom = {...(!measured ? unavailable('Measured headroom is unavailable')
    : r.headroom >= headroom_minimum ? passed({}) : failed('Headroom is below the configured minimum')),
    value:measured ? r.headroom : null,minimum:headroom_minimum};
  const parent_sound = !trusted || typeof r.parent_mandatory_passed !== 'boolean'
    ? unavailable('Independent development evidence must confirm mandatory parent behavior')
    : r.parent_mandatory_passed ? passed({evidence_ref:refIdentity(reproduction.ref)}) : failed('The parent failed mandatory development behavior');
  const opening = {recurrence,reproduction:reproduced,headroom,parent_sound,budget:checkOpportunityBudget(budget)};
  const blocked = Object.values(opening).filter(check => check.status !== 'passed');
  const rejection = blocked.find(check => check.status === 'failed');
  return {...candidate,opening,status:blocked.length ? 'candidate' : 'open',
    decision:rejection ? 'NO_ATTEMPT' : blocked.length ? 'NEEDS_REVIEW' : null,
    reason:rejection?.reason ?? blocked[0]?.reason ?? null};
}
export function rankOpportunities(opportunities, ledger) {
  return [...opportunities].sort((a,b)=>{
    const tasks=new Set(b.tasks).size-new Set(a.tasks).size;
    if(tasks)return tasks;
    for(const field of ['contract_gap','attribution_confidence']) {
      const av=a[field],bv=b[field];
      if(Number.isFinite(av)!==Number.isFinite(bv))return Number.isFinite(av)?-1:1;
      if(Number.isFinite(av)&&av!==bv)return bv-av;
    }
    const ac=a.spark_time_estimate,bc=b.spark_time_estimate;
    if(Number.isFinite(ac)!==Number.isFinite(bc))return Number.isFinite(ac)?-1:1;
    return (Number.isFinite(ac)&&ac!==bc ? ac-bc : a.id.localeCompare(b.id));
  });
}
export function diagnose(opportunity, evidence, profile, ledger=[]) {
  if (evidence?.reproduction !== undefined) {
    const {reproduction, ...diagnosis} = evidence;
    evidence = diagnosis;
  }
  const needs=reason=>({...opportunity,decision:'NEEDS_REVIEW',reason,diagnosis:evidence ?? null});
  if (opportunity.status !== 'open' || !['recurrence','reproduction','headroom','parent_sound','budget']
    .every(key => opportunity.opening?.[key]?.status === 'passed')) {
    return {...opportunity,decision:opportunity.decision ?? 'NEEDS_REVIEW',
      reason:opportunity.reason ?? 'Opportunity opening conditions are incomplete'};
  }
  if (!evidence || typeof evidence !== 'object') return needs('Diagnosis evidence unavailable');
  if (!Array.isArray(evidence.alternative_causes) || evidence.alternative_causes.length<profile.diagnosis.min_competing_causes ||
      evidence.alternative_causes.some(c=>!c?.cause || !c.rejected_by)) return needs('Competing causes need discriminating evidence');
  if(!evidence.alternative_causes.some(c=>/measurement|artefact|artifact|harness/i.test(c.cause)))return needs('Measurement artefact must be considered');
  if (!(evidence.success_habits?.length) || !evidence.factory_trace || !evidence.falsification_checks?.length || !evidence.mechanism) return needs('Trace, success habits, mechanism and falsification evidence required');
  if (evidence.attribution==='missing_capability') return {...opportunity,decision:'REQUEST_NEW_CC',diagnosis:evidence};
  if (evidence.attribution==='infeasible_contract') return {...opportunity,decision:'REPORT_INFEASIBLE',diagnosis:evidence};
  if (!['implementation','verifier_defect','binding_composition'].includes(evidence.attribution)) return {...opportunity,decision:'NO_ATTEMPT',reason:'Cause routes outside authorized reusable-object changes',diagnosis:evidence};
  if (!evidence.authorized_component || !evidence.new_diagnosis_ref) return needs('Authorized component and immutable diagnosis reference required');
  if(ledger.some(e=>JSON.stringify(e.target_ref)===JSON.stringify(opportunity.target_ref)&&e.outcome==='critic_rejected'&&e.hypothesis===evidence.mechanism))return needs('Rejected mechanism cannot be repeated unchanged');
  const recent=ledger.filter(e=>JSON.stringify(e.target_ref)===JSON.stringify(opportunity.target_ref)).slice(-profile.ledger.stall_window_sessions);
  if (recent.some(e=>e.outcome==='NO_IMPROVEMENT' && e.symptom===opportunity.symptom && e.diagnosis_ref===evidence.new_diagnosis_ref)) return needs('Same target and symptom require a new diagnosis after no improvement');
  if (recent.length===profile.ledger.stall_window_sessions && recent.every(e=>!e.gain_beyond_noise) && recent.some(e=>e.attribution===evidence.attribution)) return needs('Stall rule requires a previously untried cause class');
  return {...opportunity,decision:'START',diagnosis:evidence};
}

export function freezeExperiment(request) {
  const required=['id','kind','question','arms','held_equal','workloads','target','guards','protocol','budget','stop_rules','required_returns','environment_record','frozen_at'];
  for (const key of required) if (request[key]===undefined || request[key]===null) throw new Error(`Experiment missing ${key}`);
  if (!request.arms.A || !request.arms.B || !request.arms.differs_in || !Number.isFinite(request.target.margin) || !request.guards.length || !request.stop_rules.length || !request.workloads.confirmation) throw new Error('Incomplete frozen experiment');
  if (request.protocol.profiler_attached!==false || request.protocol.order!=='alternate' || !Number.isFinite(request.protocol.warmup_discard)) throw new Error('Scored protocol must separate profiling, alternate arms and use measured warmup');
  const frozen=structuredClone(request); frozen.sha256=digest(request); return Object.freeze(frozen);
}

/** A deterministic trace extract: one exact source quote per claim, no blame. */
export function summarizeTrace({id,sha256,text,visibility},profile) {
  if(visibility!=='development')throw new Error('Hidden or restricted trace cannot enter an orchestrator summary');
  if(typeof text!=='string'||!sha256||!id||createHash('sha256').update(text).digest('hex')!==sha256)throw new Error('Trace identity must match exact source text');
  if(/-----BEGIN [^-]*PRIVATE KEY-----/.test(text))throw new Error('Credential-bearing trace cannot be summarized');
  const max=profile.trace_summary?.max_chars;
  if(!Number.isInteger(max)||max<=0)throw new Error('Configured trace summary bound required');
  const claims=[];let used=0;
  for(const [index,line] of text.split(/\r?\n/).entries()) {
    if(/password|secret|token\s*[:=]|api[_-]?key|PRIVATE KEY/i.test(line))continue;
    if(used+line.length>max)break;
    if(line){claims.push({text:line,source:{trace_id:id,sha256,line:index+1,quote:line},knowledge_status:'reported'});used+=line.length;}
  }
  return {trace_id:id,sha256,claims,truncated:used<text.length,attribution:null};
}
