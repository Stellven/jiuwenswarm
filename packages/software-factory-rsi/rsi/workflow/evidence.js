import { createHash } from 'node:crypto';
const digest = x => createHash('sha256').update(JSON.stringify(x)).digest('hex');
const value = m => m?.status==='measured' && Number.isFinite(m.value) ? m.value : null;

/** Canonical finished-run observations are supplied by a reviewed adapter. */
export function observe(runs, profile) {
  const groups=new Map(), unavailable=[];
  for (const run of runs) {
    if (run.status!=='finished') continue;
    const runGaps=(run.unavailable??[]).filter(reason=>typeof reason==='string'&&reason.length);
    for(const reason of runGaps)unavailable.push({run:run.id,status:'unavailable',reason});
    if(!(run.signals?.length)&&!runGaps.length)unavailable.push({run:run.id,status:'unavailable',reason:'No canonical signals supplied for this finished run'});
    for (const signal of run.signals??[]) {
      if (value(signal.metric)===null || value(signal.baseline)===null || !run.environment_ref) { unavailable.push({run:run.id,quantity:signal.metric?.quantity,status:'unavailable',reason:'Measured symptom, baseline and frozen environment are required'}); continue; }
      const metric=signal.metric, baseline=signal.baseline;
      if (metric.quantity!==baseline.quantity || metric.unit!==baseline.unit || metric.boundary!==baseline.boundary || metric.aggregation!==baseline.aggregation || !['higher','lower'].includes(metric.direction)) { unavailable.push({run:run.id,status:'invalid',reason:'Metric and baseline semantics do not match'}); continue; }
      const adverse=metric.direction==='higher' ? metric.value<baseline.value : metric.value>baseline.value;
      if (!adverse) continue;
      const key=JSON.stringify([signal.target_ref,metric.quantity,metric.unit,metric.boundary,metric.aggregation,run.environment_ref,baseline.value,signal.symptom]);
      const group=groups.get(key)??{key,target_ref:signal.target_ref,symptom:signal.symptom,metric,baseline,environment_ref:run.environment_ref,runs:[],tasks:[],evidence_refs:[]};
      group.runs.push(run.id); group.tasks.push(run.task_id); group.evidence_refs.push(...(signal.evidence_refs??[])); groups.set(key,group);
    }
  }
  const opportunities=[...groups.values()].filter(g=>new Set(g.runs).size>=profile.opportunity.min_runs && new Set(g.tasks.filter(Boolean)).size>=profile.opportunity.min_distinct_tasks).map(g=>({...g,id:`opportunity/${digest(g)}`,runs:[...new Set(g.runs)],tasks:[...new Set(g.tasks)],status:'open',trigger:'rsi_selected',attribution:null}));
  return {opportunities,unavailable,reason:opportunities.length ? null : unavailable.length ? 'Observation mapping incomplete; recurring comparable symptoms cannot be assessed from the available runs' : 'No recurring comparable symptom meets the configured run and task thresholds'};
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
  const needs=reason=>({...opportunity,status:'NEEDS_REVIEW',decision:'NEEDS_REVIEW',reason,diagnosis:evidence});
  if (!evidence?.reproduction || evidence.reproduction.symptom_reproduced!==true) return evidence?.reproduction?.symptom_reproduced===false ? {...opportunity,decision:'NO_ATTEMPT',reason:'Symptom did not reproduce'} : needs('Reproduction unavailable');
  const r=evidence.reproduction;
  if (!r.parent_ref || JSON.stringify(r.parent_ref)!==JSON.stringify(opportunity.target_ref) || !r.environment_ref || JSON.stringify(r.environment_ref)!==JSON.stringify(opportunity.environment_ref) || !r.evidence_ref) return needs('Exact parent, reproduction evidence and matching frozen environment required');
  if (!Number.isFinite(r.headroom)) return needs('Headroom unavailable');
  if (r.headroom<profile.opportunity.headroom_minimum) return {...opportunity,decision:'NO_ATTEMPT',reason:'Headroom below configured minimum'};
  if (r.parent_mandatory_passed!==true) return needs('Parent mandatory tests not confirmed');
  if ((evidence.alternative_causes??[]).length<profile.diagnosis.min_competing_causes || evidence.alternative_causes.some(c=>!c.cause || !c.rejected_by)) return needs('Competing causes need discriminating evidence');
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
  return {...opportunity,decision:'START',status:'START',diagnosis:evidence};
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
