import { setTimeout as delay } from 'node:timers/promises';
import { reconcileOutcome, sameRef, validateReceipt } from '../../rsi/adapters/index.js';
import { ensure } from '../../rsi/core/errors.js';
import { createRecord, deepFreeze, digest } from '../../rsi/records/index.js';
import { checkOpportunityBudget, evaluateOpportunity } from '../../rsi/workflow/evidence.js';

const operationName = 'submit_lab_experiment';
const keyPrefix = 'm2-reproduction/';
const terminal = ['completed','failed','cancelled'];
const named = value => typeof value === 'string' && value.trim().length > 0;

function developmentRecord(controller, ref, kind, type) {
  const record = controller.store.resolve(ref);
  ensure(record.factory_id === controller.factoryId && record.visibility === 'development' &&
    record.kind === kind && (!type || record.payload.artifact_type === type),
  'INVALID_REPRODUCTION_PIN','Expected a frozen development record for this Factory');
  return record;
}

function readPlan(controller, planRef, candidateRef) {
  const record = developmentRecord(controller,planRef,'artifact','m2_reproduction_plan');
  const plan = record.payload.content;
  ensure(['human','controller'].includes(record.producer.role) && plan &&
    sameRef(plan.candidate_ref,candidateRef) && ['task_id','package_id','run_id'].every(key=>named(plan.producer?.[key])),
  'INVALID_REPRODUCTION_PLAN','The reviewed plan must pin this candidate, task, package and independent run');
  const assessment = developmentRecord(controller,candidateRef,'artifact','m2_opportunity_assessment');
  const candidate = assessment.payload.content;
  ensure(assessment.producer.role==='controller' && candidate?.status==='candidate' &&
    candidate.opening?.reproduction?.status==='unavailable' &&
    sameRef(candidate.target_ref,plan.parent_ref) && sameRef(candidate.profile_ref,plan.profile_ref) &&
    sameRef(candidate.environment_ref,plan.environment_ref),
  'INVALID_REPRODUCTION_CANDIDATE','Plan requires a recurring candidate awaiting independent reproduction');
  const target = developmentRecord(controller,plan.parent_ref,'target');
  ensure(['cc','planner'].includes(target.payload.target_kind),'INVALID_REPRODUCTION_CANDIDATE',
    'A1 reproduction requires an eligible Factory target');
  const profile = developmentRecord(controller,plan.profile_ref,'artifact','m2_opportunity_profile');
  ensure(sameRef(profile.payload.content.parent_ref,plan.parent_ref),'INVALID_REPRODUCTION_PIN',
    'Development profile must bind to the exact parent');
  developmentRecord(controller,plan.environment_ref,'artifact','m2_measurement_environment');
  const inputs = developmentRecord(controller,plan.inputs_ref,'artifact','m2_approved_development_inputs');
  ensure(['human','controller'].includes(inputs.producer.role),'INVALID_REPRODUCTION_PIN',
    'Reproduction inputs require trusted host approval');
  const budget = developmentRecord(controller,plan.budget_ref,'budget');
  ensure(budget.producer.role==='human','BUDGET_REQUIRED','Plan budget must be granted by the human');
  const refs = [candidateRef,plan.parent_ref,plan.profile_ref,plan.environment_ref,plan.inputs_ref,plan.budget_ref];
  ensure(refs.every(ref=>record.refs.some(pin=>sameRef(pin,ref))), 'INVALID_REPRODUCTION_PLAN',
    'The immutable plan must reference every pinned input');
  const {opening} = evaluateOpportunity(candidate,{},controller.profile);
  ensure(opening.recurrence.status==='passed' && !candidate.runs.includes(plan.producer.run_id) &&
    plan.producer.run_id!==plan.baseline?.run_id,
    'INVALID_REPRODUCTION_CANDIDATE','The exact recurring comparison requires a distinct reproduction run');
  return {plan,candidate};
}

function verifyLaunch(controller, state, session, plan, {replay = false} = {}) {
  const budget = state.budget;
  ensure(budget && sameRef(state.budgetRef,plan.budget_ref), 'BUDGET_REQUIRED','Frozen human budget must still be current');
  ensure(state.level!=='A0' && budget.autonomy_level_ceiling!=='A0','AUTONOMY_REQUIRED','Reproduction requires A1');
  const now = controller.now();
  ensure(Date.parse(budget.expires_at)>now,'BUDGET_EXPIRED','Frozen human budget has expired');
  const deadline = Date.parse(plan.deadline);
  ensure(deadline>now && deadline<=Date.parse(budget.expires_at),'DEADLINE_EXCEEDED',
    'Reproduction deadline must fit the active human budget');
  const map = developmentRecord(controller,session.mapRef,'factory_map_snapshot');
  const published = controller.store.events({type:'map_published'}).map(event=>event.payload.ref)
    .findLast(ref=>controller.store.resolve(ref).factory_id===map.factory_id);
  const reads = state.readiness.read_runs;
  const submit = state.readiness[operationName];
  ensure(!session.paused && (!replay || session.status==='diagnosing') && (!published || sameRef(published,session.mapRef)) &&
    reads?.status==='verified' && sameRef(reads.evidence?.map_ref,session.mapRef) &&
    submit?.status==='verified' && sameRef(submit.evidence?.map_ref,session.mapRef) &&
    sameRef(submit.evidence?.adapter_ref,session.adapterRef) && sameRef(submit.evidence?.environment_ref,plan.environment_ref),
  'OPERATION_UNVERIFIED','Current map and verified read and Lab submission capabilities are required');
  if (!replay) {
    const check = checkOpportunityBudget({state,now,diagnosisCost:plan.diagnosis_cost,sessionCost:plan.session_cost});
    ensure(check.status==='passed','BUDGET_EXHAUSTED',check.reason);
    ensure(plan.diagnosis_cost.hidden_loop_queries===0,
      'INVALID_REPRODUCTION_PLAN','Development reproduction requires visible inputs');
  }
}

const isReproduction = op => op?.operation===operationName && op.key.startsWith(keyPrefix) && !!op.request.args.plan_ref;

function entry(state, operation, info = {}) {
  const {key,sessionId,status,receipt,request,error} = operation;
  const finished = resultFor(state,operation);
  return {key,status:status==='completed'?'awaiting_report':status,
    job_id:receipt?.job_id??request.args.expected_job_id??null,report_sha256:receipt?.report_sha256??null,
    plan_ref:request.args.plan_ref,candidate_ref:request.args.candidate_ref,
    assessment_ref:null,opportunity_ref:null,reproduction_ref:null,
    reason:(operation.pollNote?.status===status?operation.pollNote.reason:null)??
      receipt?.reason??(['intent','outcome_unknown'].includes(status)?error?.message:null)??null,
    ...finished,...info};
}

function resultFor(state,operation) {
  const result = state.sessions[operation.sessionId]?.result;
  return result?.key===operation.key?result:null;
}

function notePoll(controller,key,status,reason) {
  controller.refresh();
  controller.noteDiagnosticPoll(key,status,reason);
  const state = controller.status();
  return entry(state,state.operations[key]);
}

/** Trusted host status projection from the same journal as the reservation. */
export function listReproductions(controller) {
  const state = controller.refresh();
  return Object.values(state.operations).filter(isReproduction).map(op=>entry(state,op));
}

async function retryStale(controller, run) {
  for (let attempt=0;;attempt++) {
    try { return await run(controller.refresh()); }
    catch (error) {
      if (!retryable(error) || attempt>=3) throw error;
      await delay((attempt+1)*20);
    }
  }
}

const retryable = error => error.code==='STALE_CONTROLLER' ||
  (error.code==='ERR_SQLITE_ERROR' && [5,6].includes(error.errcode & 0xff));

function bindReceipt(controller,intent,receipt) {
  const current = controller.refresh().operations[intent.key];
  validateReceipt(receipt,intent.request,{adapterVersion:intent.adapter_version});
  const expected = intent.request.args.expected_job_id;
  ensure(!expected || expected===receipt.job_id,'INVALID_RECEIPT','Lab receipt differs from the reserved job identity');
  ensure(!current.receipt || current.receipt.job_id===receipt.job_id,'INVALID_RECEIPT',
    'Lab receipt returned a different job for the durable reproduction');
  if (current.status==='running' && ['pending','outcome_unknown'].includes(receipt.status)) return current.receipt;
  return receipt;
}

/** Commit the diagnostic session, exact operation and reservation before calling the producer. */
export async function submitReproduction({controller,candidateRef,planRef,session,bridge,reportReader}) {
  const {plan,candidate} = readPlan(controller,planRef,candidateRef);
  const key = keyPrefix+digest([controller.factoryId,candidate.id,planRef]);
  return retryStale(controller,async state=>{
    if (state.operations[key]) return pollReproduction({controller,key,bridge,reportReader});
    ensure(!state.opportunityOpenings?.[candidate.id],'REPRODUCTION_ALREADY_OPEN',
      'Candidate already has an open opportunity');
    const active = Object.values(state.operations).filter(isReproduction)
      .some(op=>op.request.args.candidate_id===candidate.id && !resultFor(state,op));
    ensure(!active,'REPRODUCTION_IN_PROGRESS','An active reproduction already owns this candidate');
    ensure(typeof bridge?.submit==='function','REPRODUCTION_BRIDGE_UNAVAILABLE','A verified Lab producer bridge is required');
    ensure(sameRef(session?.targetRef,plan.parent_ref) && sameRef(session.profileRef,plan.profile_ref),
      'INVALID_REPRODUCTION_PIN','Diagnostic session must pin the reviewed parent and profile');
    for (const ref of [session.adapterRef,session.policyRef,...(session.improverRefs??[])]) {
      developmentRecord(controller,ref,'artifact');
    }
    verifyLaunch(controller,state,session,plan);
    const sessionId = `${key}/diagnosis`;
    const expectedJob = bridge.jobId?.(key) ?? null;
    ensure(expectedJob===null || named(expectedJob),'INVALID_REPRODUCTION_PLAN','Reserved job id must be named');
    const request = {idempotencyKey:key,sessionId,operation:operationName,deadline:plan.deadline,
      inputs:[plan.parent_ref,plan.environment_ref,plan.inputs_ref,candidateRef,planRef,
        session.mapRef,session.policyRef,...session.improverRefs],cost:plan.diagnosis_cost,
      args:{plan_ref:planRef,candidate_ref:candidateRef,candidate_id:candidate.id,task_id:plan.producer.task_id,
        package_id:plan.producer.package_id,run_id:plan.producer.run_id,expected_job_id:expectedJob}};
    try {
      await controller.dispatchDiagnostic(request,{...session,id:sessionId,symptom:candidate.symptom},
        async intent=>bindReceipt(controller,intent,await bridge.submit(intent,plan)));
    } catch (error) {
      if (retryable(error)) throw error;
      const updated = controller.refresh();
      const op = updated.operations[key];
      if (!op) throw error;
      return entry(updated,op);
    }
    return finishIfReady(controller,key,plan,candidate,reportReader);
  });
}

/** Reconcile a known key first. Replay only after authoritative absence and deduplication support. */
export async function pollReproduction({controller,key,bridge,reportReader}) {
  return retryStale(controller,async state=>{
    const op = state.operations[key];
    ensure(isReproduction(op),'UNKNOWN_REPRODUCTION','No durable reproduction owns this key');
    const {plan,candidate} = readPlan(controller,op.request.args.plan_ref,op.request.args.candidate_ref);
    if (!terminal.includes(op.status)) {
      if (typeof bridge?.lookup!=='function') return notePoll(controller,key,op.status,'Lab lookup is unavailable');
      let holdReason;
      try {
        await controller.reconcile(key,async intent=>{
          const lookup = reconcileOutcome(intent.request,await bridge.lookup(intent,plan));
          const latest = controller.refresh();
          const current = latest.operations[key];
          if (lookup.action==='record') return bindReceipt(controller,intent,lookup.receipt);
          if (lookup.action==='retry_same_key' && !current.receipt && typeof bridge.submit==='function') {
            verifyLaunch(controller,latest,latest.sessions[current.sessionId],plan,{replay:true});
            return bindReceipt(controller,intent,await bridge.submit(intent,plan));
          }
          holdReason = lookup.reason ?? 'The durable job could not be resolved by its current lookup';
          ensure(false,'OUTCOME_UNKNOWN',holdReason);
        });
      } catch (error) {
        if (retryable(error)) throw error;
        return notePoll(controller,key,op.status,holdReason??error.message??'Lab outcome is unknown');
      }
      const updated = controller.refresh().operations[key];
      if (updated.pollNote) notePoll(controller,key,updated.status,null);
    }
    return finishIfReady(controller,key,plan,candidate,reportReader);
  });
}

async function finishIfReady(controller,key,plan,candidate,reportReader) {
  let state = controller.refresh();
  let op = state.operations[key];
  if (!terminal.includes(op.status) || resultFor(state,op)) return entry(state,op);
  let reproductionRef = null;
  let reason = op.receipt.reason ?? null;
  let resultStatus = op.status;
  if (op.status==='completed') {
    const waiting = reason => notePoll(controller,key,op.status,reason);
    if (typeof reportReader!=='function') return waiting('Development Lab report reader is unavailable');
    let reviewed;
    try { reviewed = await reportReader(deepFreeze({plan,candidate,operation:op,receipt:op.receipt})); }
    catch (error) {
      if(retryable(error)) throw error;
      return waiting(error.message??'Development Lab report is unavailable');
    }
    if (!reviewed || reviewed.status==='awaiting_report') return waiting(reviewed?.reason??'Waiting for the development Lab report');
    if (reviewed.status!=='invalid_report' && reviewed.reproductionRef &&
        matchingProof(controller,reviewed.reproductionRef,candidate,plan)) {
      reproductionRef = reviewed.reproductionRef;
    } else {
      reason = reviewed.reason??(reviewed.reproductionRef
        ? 'Independent evidence does not bind to the frozen reproduction'
        : 'Development Lab report was invalid');
      resultStatus = 'invalid_report';
    }
  }
  state = controller.refresh();
  op = state.operations[key];
  if (resultFor(state,op)) return entry(state,op);
  const outcome = {completed:'UNEVALUATED_CANDIDATE',failed:'ERROR',cancelled:'CANCELLED',invalid_report:'INVALID'}[resultStatus];
  return controller.finishObservedOpportunity({operationKey:key,candidate,reproductionRef,sessionCost:plan.session_cost,outcome,
    retain(decision,opportunityRef) {
      const status = resultStatus==='completed'
        ? opportunityRef?'opened':decision.decision==='NO_ATTEMPT'?'no_attempt':'needs_review'
        : resultStatus;
      const refs = [op.request.args.plan_ref,op.request.args.candidate_ref,...(reproductionRef?[reproductionRef]:[]),
        ...(opportunityRef?[opportunityRef]:[])];
      const result = entry(state,op,{status,reason:reason??decision.reason,opportunity_ref:opportunityRef,
        reproduction_ref:reproductionRef});
      const assessmentRef = controller.store.put(createRecord({id:`${key}/assessment`,kind:'artifact',
        factory_id:controller.factoryId,created_at:new Date(controller.now()).toISOString(),refs,
        payload:{artifact_type:'m2_reproduction_assessment',content:{...decision,reproduction_result:result}}}));
      return {...result,assessment_ref:assessmentRef};
    }});
}

function matchingProof(controller,ref,candidate,plan) {
  let evidence;
  try { evidence=controller.readOpportunityReproduction(ref)?.payload; }
  catch (error) {
    if (['INVALID_REFERENCE','FORGED_REFERENCE','MISSING_ARTIFACT'].includes(error.code)) return false;
    throw error;
  }
  return evidence?.candidate_id===candidate.id && evidence.comparison_key===candidate.key &&
    evidence.run_id===plan.producer.run_id && sameRef(evidence.parent_ref,plan.parent_ref) &&
    sameRef(evidence.environment_ref,plan.environment_ref) && sameRef(evidence.inputs_ref,plan.inputs_ref);
}
