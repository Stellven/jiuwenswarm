import { ensure } from '../core/errors.js';
import { validateReference } from '../records/index.js';
import { IMPROVABLE_SKILLS } from '../skills/index.js';

const closedStatuses = new Set(['QUALIFIED','critic_rejected','NO_IMPROVEMENT','INVALID','ERROR','CANCELLED','SECURITY_HALTED','UNEVALUATED_CANDIDATE']);
const comparisonGuards = Object.freeze(['no_more_rollbacks','no_more_security_halts','no_more_critic_rejects','no_lower_confirmation_yield']);
const attestationGuards = Object.freeze(['rollbacks','security_halts','critic_rejects','confirmation_yield']);
const costUnits = ['tokens','spark_time_h'];
const sameRef = (left,right) => Boolean(left && right && left.id === right.id && left.sha256 === right.sha256);
const nonnegative = value => Number.isFinite(value) && value >= 0;
const closedFactorySession = session => session?.scope === 'factory' && session.diagnostic !== true && typeof session.id === 'string' &&
  session.id.length > 0 && closedStatuses.has(session.status);

function ratio(numerator,denominator) { return denominator ? {status:'measured',value:numerator/denominator,numerator,denominator} : {status:'unavailable',value:null,numerator,denominator}; }
const body=e=>e.payload??e;
export function improverMetrics(entries, opportunities=[], findings=[]) {
  const raw=entries.map(body);
  const latest=new Map();
  raw.forEach((e,index)=>latest.set(e.change_ref?.id??e.change?.child_ref?.id??e.change?.id??`entry:${index}`,e));
  const ledger=[...latest.values()], closed=ledger.filter(e=>e.session_id || e.session_ref);
  const predictions=ledger.filter(e=>Number.isFinite(e.predictions?.affected_predicted)&&Number.isFinite(e.predictions?.affected_hit));
  const confirmed=ledger.filter(e=>e.outcome==='promoted' && e.watch_completed===true);
  const costs={};
  for (const unit of ['tokens','spark_time_h','model_calls']) {
    const latestSessionCosts=new Map();
    raw.forEach((e,index)=>latestSessionCosts.set(e.session_id??e.session_ref?.id??`entry:${index}`,e.costs?.[unit]));
    const values=[...latestSessionCosts.values()],known=values.every(Number.isFinite);
    costs[unit]=known ? ratio(values.reduce((sum,cost)=>sum+cost,0),confirmed.length) : {status:'unavailable',value:null,reason:'Costs incomplete; unknown is not zero'};
  }
  const rejects={}; for (const e of ledger.filter(e=>e.outcome==='critic_rejected')) rejects[e.reject_class??'unavailable']=(rejects[e.reject_class??'unavailable']??0)+1;
  const sessions=new Map(); for (const e of closed) sessions.set(e.session_id??e.session_ref?.id??e.session_ref,e);
  const sessionValues=[...sessions.values()];
  const admitted=ledger.filter(e=>e.admitted===true), diagnoses=opportunities.filter(o=>typeof o.attribution_overturned==='boolean');
  const reviewed=findings.filter(f=>typeof f.later_confirmed==='boolean'||f.status==='contradicted');
  return {prediction_hit_rate:ratio(predictions.reduce((n,e)=>n+e.predictions.affected_hit,0),predictions.reduce((n,e)=>n+e.predictions.affected_predicted,0)),attribution_overturned:ratio(diagnoses.filter(o=>o.attribution_overturned).length,diagnoses.length),component_yield:ratio(sessionValues.filter(e=>['qualified','promoted','QUALIFIED'].includes(e.outcome)).length,sessionValues.length),confirmation_yield:ratio(admitted.filter(e=>e.confirmation_passed===true).length,admitted.length),rollbacks:ledger.filter(e=>e.outcome==='rolled_back').length,critic_rejects:rejects,cost_per_confirmed_improvement:costs,map_accuracy:ratio(reviewed.filter(f=>f.later_confirmed===true&&f.status!=='contradicted').length,reviewed.length)};
}
export function selectImproverCampaign({ledger=[],opportunities=[],profile,level,activeCampaigns=[],skillRefs=[],memoryEntries=[],closedSessions=[]}) {
  const unavailable = reason => ({status:'unavailable',reason});
  if (!['A2','A3','A4'].includes(level)) return unavailable('Improver campaigns require A2');
  if (activeCampaigns.length) return unavailable('One improver campaign is already active');
  const limits = profile.improver;
  if (![limits?.min_closed_opportunities,limits?.min_recurring_sessions].every(n => Number.isSafeInteger(n) && n > 0)) {
    return unavailable('Improver campaign evidence thresholds are unavailable');
  }
  const closedOpportunities = new Set(opportunities.map(body).filter(o => typeof o.id === 'string' && o.id &&
    typeof o.closed_at === 'string' && Number.isFinite(Date.parse(o.closed_at))).map(o => o.id));
  if (closedOpportunities.size < limits.min_closed_opportunities) return unavailable('Insufficient closed opportunities for custodian replay');

  const closedById = new Map(closedSessions.filter(closedFactorySession).map(s => [s.id,s]));
  const ledgerById = new Map(ledger.filter(e => e.type === 'ledger' && typeof e.id === 'string').map(e => [e.id,e.payload]));
  const availableSkills = new Map(skillRefs.filter(s => IMPROVABLE_SKILLS.includes(s.name)).map(s => [s.name,s]));
  const patterns = new Map();
  for (const entry of memoryEntries) {
    if (entry.status !== 'referee_confirmed' || typeof entry.id !== 'string' || !entry.id) continue;
    const skillCause = entry.target?.kind === 'rsi_skill';
    for (const attempt of entry.attempts ?? []) {
      const session = closedById.get(attempt.sessionId);
      if (!session || attempt.current !== true) continue;
      for (const lifecycle of attempt.lifecycle ?? []) {
        const row = ledgerById.get(lifecycle.ledgerEventId);
        if (row?.session_id !== attempt.sessionId || !sameRef(row.change?.child_ref ?? row.child_ref, attempt.childRef)) continue;
        const name = skillCause ? entry.target.name : row.skill_name;
        const symptom = skillCause ? entry.rootCause : row.symptom;
        if (!availableSkills.has(name) || typeof symptom !== 'string' || !symptom.trim()) continue;
        if (!skillCause && (row.outcome !== 'memory_evidence' || !/^[a-f0-9]{64}$/.test(row.qualification_digest) ||
          row.skill_content_sha256 !== availableSkills.get(name).sha256 || !session.improverRefs?.some(ref => sameRef(ref,row.skill_ref)) ||
          !attempt.outcomes?.some(outcome => outcome.current === true && outcome.cause_consistent === true &&
            outcome.qualificationDigest === row.qualification_digest))) continue;
        const key = JSON.stringify([entry.id,name,symptom]);
        const pattern = patterns.get(key) ?? {entryId:entry.id,name,symptom,sessions:new Set()};
        pattern.sessions.add(attempt.sessionId);
        patterns.set(key,pattern);
      }
    }
  }
  const pattern = [...patterns.values()].filter(p => p.sessions.size >= limits.min_recurring_sessions).sort((a,b) =>
    b.sessions.size - a.sessions.size || a.entryId.localeCompare(b.entryId) || a.name.localeCompare(b.name) || a.symptom.localeCompare(b.symptom))[0];
  if (!pattern) return unavailable('No confirmed memory pattern links an improvable skill to enough distinct closed factory sessions');
  return {status:'open',scope:'improver',skill_ref:availableSkills.get(pattern.name),symptom:pattern.symptom,
    memory_entry_id:pattern.entryId,evidence_sessions:[...pattern.sessions],supporting_policy_clauses:['8','9'],
    competing_causes:['factory changed','evidence missing','target poorly chosen','skill used available evidence incorrectly'],
    qualification:{component:'custodian_replay',confirmation:'paired_fresh_sessions',guards:[...comparisonGuards]}};
}

export function validatePairedConfirmation(result, {parentSkillRef, childSkillRef} = {}) {
  const code = 'INVALID_PAIRED_CONFIRMATION';
  ensure(result?.kind === 'paired_sessions' && result.equal_budgets === true && result.comparable_opportunities === true,
    code, 'Improver confirmation requires comparable paired sessions and equal budgets');
  validateReference(result.parent_skill_ref);
  validateReference(result.child_skill_ref);
  ensure(result.parent_skill_ref.id !== result.child_skill_ref.id && result.parent_skill_ref.sha256 !== result.child_skill_ref.sha256 &&
    (!parentSkillRef || sameRef(result.parent_skill_ref,parentSkillRef)) && (!childSkillRef || sameRef(result.child_skill_ref,childSkillRef)),
    code, 'Improver confirmation must bind the exact distinct parent and child skills');
  ensure(result.guards && [comparisonGuards,attestationGuards].some(keys => keys.every(key => result.guards[key] === true)) &&
    Object.values(result.guards).every(value => value === true), code, 'All paired-session guards must pass');
  ensure(nonnegative(result.parent_confirmed_per_budget) && nonnegative(result.child_confirmed_per_budget),
    code, 'Paired confirmation measurements must be available and nonnegative');
  return result.child_confirmed_per_budget > result.parent_confirmed_per_budget;
}

// The controller authenticates the evidence, chooses the cohorts, and supplies
// controller-retained factory sessions. This calculation uses their outcomes
// and spending rather than rates or conclusions in the supplied evidence.
export function validateImproverProbation(payload, {parentSkillRef,childSkillRef,baselineSessions,probationSessions,minSessions=5}) {
  const code = 'INVALID_IMPROVER_PROBATION';
  validateReference(parentSkillRef);
  validateReference(childSkillRef);
  ensure(parentSkillRef.id !== childSkillRef.id && parentSkillRef.sha256 !== childSkillRef.sha256 &&
    payload?.kind === 'improver_probation' && sameRef(payload.parent_skill_ref,parentSkillRef) && sameRef(payload.child_skill_ref,childSkillRef),
    code, 'Probation evidence must bind the exact distinct parent and child skills');
  ensure(Number.isSafeInteger(minSessions) && minSessions > 0, code, 'Probation requires a configured session count');
  const cohorts = [[baselineSessions,payload.baseline_session_ids,parentSkillRef,childSkillRef],
    [probationSessions,payload.probation_session_ids,childSkillRef,parentSkillRef]];
  const used = new Set();
  for (const [sessions,ids,skillRef,otherRef] of cohorts) {
    ensure(Array.isArray(sessions) && Array.isArray(ids) && sessions.length === ids.length && sessions.length <= minSessions,
      code, 'Evidence must list the controller-selected probation and baseline sessions');
    for (const [index,session] of sessions.entries()) {
      const id = ids[index];
      ensure(typeof id === 'string' && id && id === session?.id && !used.has(id) && closedFactorySession(session) &&
        Array.isArray(session.improverRefs) && session.improverRefs.some(ref => sameRef(ref,skillRef)) &&
        !session.improverRefs.some(ref => sameRef(ref,otherRef)), code,
      'Probation requires distinct closed factory sessions with the correct frozen skill');
      used.add(id);
    }
  }
  if (baselineSessions.length < minSessions || probationSessions.length < minSessions) {
    return {status:'pending',reason:'The probation and baseline cohorts need more closed sessions'};
  }
  if ([...baselineSessions,...probationSessions].some(session => session.standing === 'rollback_pending' ||
    session.standing === 'factory-confirmed' || (session.standing === 'live_plans' && session.watchCompleted !== true))) {
    return {status:'pending',reason:'Factory standing or watch outcomes are still pending in the comparison cohorts'};
  }

  function cohortCosts(sessions) {
    const retainedChildren = new Set();
    for (const session of sessions) {
      if (session.standing !== 'live_plans' || session.watchCompleted !== true || session.confirmation?.verdict !== 'QUALIFIED') continue;
      const child = validateReference(session.change?.child_ref);
      retainedChildren.add(JSON.stringify([child.id,child.sha256]));
    }
    return Object.fromEntries(costUnits.map(unit => {
      const costs = sessions.map(session => session.spent?.[unit]);
      const total = costs.every(nonnegative) ? costs.reduce((sum,cost) => sum + cost,0) : null;
      return [unit,nonnegative(total) ? ratio(total,retainedChildren.size) :
        {status:'unavailable',value:null,numerator:null,denominator:retainedChildren.size}];
    }));
  }
  const baseline = cohortCosts(baselineSessions);
  const probation = cohortCosts(probationSessions);
  const costs = {baseline,probation};
  if (costUnits.some(unit => baseline[unit].status !== 'measured' || probation[unit].status !== 'measured')) {
    return {status:'pending',reason:'Costs or the number of retained confirmed improvements do not support a comparison',costs};
  }
  const worse = costUnits.some(unit => probation[unit].value > baseline[unit].value);
  return {status:worse ? 'regressed' : 'complete',worse_cost_per_improvement:worse,costs};
}
