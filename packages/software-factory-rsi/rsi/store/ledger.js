import { canonicalJSON, deepFreeze } from '../records/index.js';
import { ensure } from '../core/errors.js';

const identity=value=>typeof value==='string'?value:canonicalJSON(value??null);
const body=entry=>entry.payload??entry;
const terminal=new Set(['critic_rejected','INVALID','invalid','NO_IMPROVEMENT','no_improvement','ERROR','error','CANCELLED','cancelled','SECURITY_HALTED','UNEVALUATED_CANDIDATE','qualified','QUALIFIED','promoted','rolled_back','retired']);

/** Return final views without deleting the append-only events that led to them. */
export function latestChanges(entries) {
  const changes=new Map();
  for(const raw of entries) {
    const entry=body(raw);
    const key=identity(entry.change_ref??entry.change?.child_ref??entry.session_id??entry.session_ref??entry.id);
    changes.set(key,entry);
  }
  return [...changes.values()];
}

export function validateAggregatePredictions(stats) {
  ensure(stats && typeof stats==='object','INVALID_PREDICTIONS','Aggregate prediction counts required');
  const allowed=['affected_predicted','affected_hit','unpredicted_regressions'];
  ensure(Object.keys(stats).every(key=>allowed.includes(key)),'HIDDEN_IDENTITY_LEAK','Prediction export accepts counts only, never hidden case identities');
  for(const key of allowed) ensure(Number.isSafeInteger(stats[key])&&stats[key]>=0,'INVALID_PREDICTIONS',`Invalid ${key}`);
  ensure(stats.affected_hit<=stats.affected_predicted,'INVALID_PREDICTIONS','Hits cannot exceed predictions');
  return deepFreeze({...stats,hit_rate:stats.affected_predicted?stats.affected_hit/stats.affected_predicted:null,status:stats.affected_predicted?'measured':'unavailable'});
}

/** Visible split use only. Hidden comparisons must be made by the custodian. */
export function scoreVisiblePredictions(predictedIds,affectedIds,regressions) {
  for(const list of [predictedIds,affectedIds,regressions]) ensure(Array.isArray(list)&&list.every(id=>typeof id==='string'),'INVALID_PREDICTIONS','Visible identifiers must be arrays of strings');
  const predicted=new Set(predictedIds),affected=new Set(affectedIds);
  return validateAggregatePredictions({affected_predicted:predicted.size,affected_hit:[...predicted].filter(id=>affected.has(id)).length,unpredicted_regressions:[...new Set(regressions)].filter(id=>!predicted.has(id)).length});
}

/** Exports deliberately omit raw qualifications, evidence bodies and split IDs. */
export function proposerHistory(entries,{targetRef,profile}) {
  const limit=profile.ledger?.unmeasured_failures_shown;
  ensure(Number.isSafeInteger(limit)&&limit>=0,'INVALID_PROFILE','Unmeasured-history cap required');
  const relevant=latestChanges(entries).filter(e=>identity(e.target_ref??e.target)===identity(targetRef));
  const unmeasured=relevant.filter(e=>!e.measured || Object.values(e.measured).every(v=>v===null));
  const retained=new Set(limit?unmeasured.slice(-limit):[]);
  return deepFreeze(relevant.filter(e=>!unmeasured.includes(e)||retained.has(e)).map(e=>({
    target_ref:e.target_ref??null,
    outcome:e.outcome,
    hypothesis:e.hypothesis??e.change?.hypothesis??null,
    part_from_diff:e.part_from_diff??e.change?.part_from_diff??null,
    reason:e.reason,
    measured:e.measured??null,
    predictions:e.predictions?validateAggregatePredictions(e.predictions):null,
    costs:e.costs??null
  })));
}

export function retirementCandidates(entries,profile) {
  const count=profile.ledger?.retirement_window_sessions;
  ensure(Number.isSafeInteger(count)&&count>0,'INVALID_PROFILE','Retirement window required');
  const groups=new Map();
  for(const entry of latestChanges(entries)) {
    if(!terminal.has(entry.outcome)) continue;
    const key=identity(entry.target_ref??entry.target);
    const sessions=groups.get(key)??new Map();
    sessions.set(identity(entry.session_id??entry.session_ref),entry);groups.set(key,sessions);
  }
  const result=[];
  for(const sessions of groups.values()) {
    const window=[...sessions.values()].slice(-count);
    if(window.length!==count||!window.every(e=>e.gain_beyond_noise===false && e.measured && Object.values(e.measured).some(Number.isFinite)))continue;
    result.push({target_ref:window.at(-1).target_ref??window.at(-1).target,session_ids:window.map(e=>e.session_id??e.session_ref),status:'removal_candidate',reason:'No positive measured effect in the configured session window',requires:['new_one_object_session','critic_review','independent_qualification','guards','factory_confirmation']});
  }
  return deepFreeze(result);
}
