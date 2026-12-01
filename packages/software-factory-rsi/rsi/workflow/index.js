import { randomUUID } from 'node:crypto';
import { createRecord } from '../records/index.js';
import { proposerHistory, retirementCandidates } from '../store/ledger.js';
import { observe, rankOpportunities, diagnose, freezeExperiment } from './evidence.js';
import { validatePairedConfirmation } from './improver.js';
import { resolveSkillRef } from '../skills/index.js';
export * from './evidence.js';
export * from './improver.js';
class BoundaryStop extends Error { constructor(boundary,reason) { super(reason);this.code='BOUNDARY_UNAVAILABLE';this.boundary=boundary; } }
const terminal=new Set(['QUALIFIED','critic_rejected','NO_IMPROVEMENT','INVALID','ERROR','CANCELLED','SECURITY_HALTED','UNEVALUATED_CANDIDATE']);
const complete=status=>['completed','succeeded'].includes(status);
const stageSkill={diagnose:'diagnose',prepareSession:'make-change',makeChange:'make-change',repairChange:'make-change',reviewChange:'critic',checkLiveness:'interpret-results',designExperiment:'design-experiment',prepareDiagnosticSession:'design-experiment',interpretResults:'interpret-results'};

/** Reviewed integrations inject capabilities; factory text is never imported.
 * planModel supplies visible immutable context refs and budget upper bounds.
 * planOperation supplies exact refs/cost/deadline/key; the controller journals it.
 * readOperation reconciles an existing key and must never submit another job. */
export async function runLoop({controller,profile,capabilities={},ledger=()=>[],opportunities=[],skillRefs=[],mapRef,signal,onEvent=()=>{}}) {
 const report={status:'stopped',cycles:[],boundary:null,reason:null,transfer_claim:'not_claimed'};
 let activeSession=null;
 const need=name=>{if(typeof capabilities[name]!=='function')throw new BoundaryStop(name,`No authorized ${name} capability is connected`);return capabilities[name];};
 const emit=async(type,payload)=>onEvent(type,payload);
 const save=(kind,payload,refs=[])=>controller.store.put(createRecord({id:`${kind}/${randomUUID()}`,kind,factory_id:controller.factoryId,producer:{role:'orchestrator',skills:[],models:[]},payload,refs}));
 function stateSession(id){return controller.status().sessions[id];}
 async function model(name,input,scope='factory',sessionId) {
  const service=need(name),plan=await need('planModel')({name,input,scope,sessionId});
  if(!Array.isArray(plan.contextRefs))throw new Error('Model plan requires explicit immutable visible contextRefs');
  for(const key of ['opportunityRef','requestRef','visible_export_ref'])if(input[key]&&!plan.contextRefs.some(r=>r.id===input[key].id&&r.sha256===input[key].sha256))throw new Error(`Model context omits required ${key}`);
  const role=name==='reviewChange'?'critic':['makeChange','repairChange','prepareSession'].includes(name)?'proposer':'orchestrator';
  const context=controller.buildContext(role,plan.contextRefs);
  if(context.some(r=>r.kind==='ledger_entry'))throw new Error('Raw ledger entries are not agent context; use bounded aggregate history');
  // Only these controller-filtered records reach an agent. Raw adapter responses,
  // target profiles and qualification records never become agent instructions.
  const pinned=sessionId?stateSession(sessionId).improverRefs:null;
  if(pinned && (!plan.skillRef || !pinned.some(r=>r.id===plan.skillRef.id&&r.sha256===plan.skillRef.sha256)))throw new Error('Model skill must match frozen session improver refs');
  let skill=(controller.activeSkills?controller.activeSkills(skillRefs):skillRefs).find(s=>s.name===stageSkill[name]);
  if(pinned) {
    skill=resolveSkillRef(controller.store,plan.skillRef,{factoryId:controller.factoryId,expectedName:stageSkill[name]});
  }
  if(!skill)throw new BoundaryStop('skills',`Versioned ${stageSkill[name]} skill is unavailable`);
  controller.charge({scope,cost:plan.cost,sessionId});
  const targetRef=sessionId?stateSession(sessionId).targetRef:input.opportunityRef?controller.store.resolve(input.opportunityRef).payload.target_ref:null;
  const history=targetRef?proposerHistory(ledger(),{targetRef,profile}):[];
  const targetName=targetRef?controller.store.resolve(targetRef).payload.object_id:undefined;
  const memory=controller.memoryContext&&targetName?controller.memoryContext(role,{targetName}):null;
  return service(Object.freeze({context,skill,history,memory,request:Object.freeze({name,scope,session_id:sessionId??null})}));
 }
 async function mutate(operation,context) {
  // Lab/referee/factory execution gets identity pins, never the diagnosis,
  // memory projection, predictions, or the complete controller session.
  if(['submit_lab_experiment','request_qualification','submit_factory_attempt','create_child'].includes(operation)) {
   const session=stateSession(context.sessionId);
   const prepared=Object.fromEntries(['id','scope','targetRef','profileRef','mapRef','policyRef','adapterRef','budgetRef','improverRefs'].filter(k=>session[k]!==undefined).map(k=>[k,session[k]]));
   context={sessionId:context.sessionId,scope:session.scope,prepared,
     ...Object.fromEntries(['stage','method','paired','requestRef'].filter(k=>context[k]!==undefined).map(k=>[k,context[k]])),
     ...(session.change?{change:{child_ref:session.change.child_ref}}:{}),
     ...(session.memoryAttemptId?{memory_binding:{cause_id:session.memoryEntryId,attempt_id:session.memoryAttemptId}}:{})};
  }
  const state=controller.status();
  if(state.readiness[operation]?.status!=='verified')throw new BoundaryStop(operation,`${operation} is not verified for this factory`);
  const plan=await need('planOperation')({operation,...context});
  if(plan.operation&&plan.operation!==operation)throw new Error('Operation plan name mismatch');
  const existing=state.operations[plan.idempotencyKey];
  if(existing) {
   if(existing.operation!==operation||existing.sessionId!==context.sessionId)throw new Error('Idempotency key belongs to different work');
   if(complete(existing.status))return existing.receipt;
   const reconciled=await controller.reconcile(plan.idempotencyKey,need('readOperation'));
   if(!complete(reconciled.status))throw new BoundaryStop(operation,`Committed operation is ${reconciled.status}; no duplicate is dispatched`);
   return reconciled;
  }
  const receipt=await controller.dispatch({...plan,operation,sessionId:context.sessionId},intent=>need('executeOperation')({intent,context}));
  if(!complete(receipt.status))throw new BoundaryStop(operation,`Operation is ${receipt.status}; reconcile committed key before continuing`);
  return receipt;
 }
 function existingReceipt(id,operation,stage) {
  return Object.values(controller.status().operations).filter(o=>o.sessionId===id&&o.operation===operation&&complete(o.status)).map(o=>o.receipt).find(r=>!stage||r.qualification?.stage===stage||r.stage===stage);
 }
 async function advance() {
  const state=controller.status(),next={A0:'A1',A1:'A2',A2:'A3',A3:'A4'}[state.level];
  if(!next)return;
  const levels=['A0','A1','A2','A3','A4'];
  if(!state.budget||levels.indexOf(next)>levels.indexOf(state.budget.autonomy_level_ceiling))return;
  if(next==='A1'&&(!mapRef||state.readiness.read_runs?.status!=='verified'))return;
  const evidence=next==='A1'?{mapRef}:capabilities.autonomyEvidence?await capabilities.autonomyEvidence({next,state}):{};
  try {controller.advanceAutonomy(next,evidence);await emit('autonomy',{level:next});}
  catch(error){if(!['AUTONOMY_EVIDENCE_REQUIRED','OPERATION_UNVERIFIED','INVALID_REFERENCE','FORGED_REFERENCE'].includes(error.code))throw error;}
 }
 async function watchSession(session) {
  const ctx={sessionId:session.id,scope:session.scope,prepared:session};
  if(session.scope==='improver'&&session.skillProbationResult?.status==='regressed') {
   controller.rollback(session.id,'skill probation cost regression');await mutate('roll_back',{...ctx,reason:'skill probation cost regression'});controller.rollback(session.id,'skill probation cost regression');return {session_id:session.id,outcome:'rolled_back'};
  }
  if(session.scope==='improver'&&!capabilities.readWatch)return {session_id:session.id,outcome:'promoted',watch_completed:false,reason:'Waiting for independent probation evidence'};
  const watch=await need('readWatch')(ctx);
  if(session.scope==='improver') {
   if(!watch?.evidence_ref||!watch.attestation)return {session_id:session.id,outcome:'promoted',watch_completed:false,reason:'Waiting for signed referee probation evidence'};
   const probation=await controller.assessSkillProbation(session.id,{evidenceRef:watch.evidence_ref,attestation:watch.attestation});
   if(probation.status==='regressed') {await mutate('roll_back',{...ctx,reason:'skill probation cost regression'});controller.rollback(session.id,'skill probation cost regression');return {session_id:session.id,outcome:'rolled_back'};}
   if(probation.status!=='complete')return {session_id:session.id,outcome:'promoted',watch_completed:false,reason:probation.reason};
   controller.completeWatch(session.id,watch.evidence_ref);
   return {session_id:session.id,outcome:'promoted',watch_completed:true};
  }
  if(watch.guard_crossed||watch.failure_rate_rise||watch.new_undeclared_behavior||(session.scope==='improver'&&watch.worse_cost_per_improvement)) {
   controller.rollback(session.id,'watch regression');await mutate('roll_back',{...ctx,reason:'watch regression'});controller.rollback(session.id,'watch regression');return {session_id:session.id,outcome:'rolled_back'};
  }
  if(watch.completed===true){if(!watch.evidence_ref)throw new Error('Watch completion requires independent evidence ref');controller.completeWatch(session.id,watch.evidence_ref);}
  return {session_id:session.id,outcome:'promoted',watch_completed:watch.completed===true};
 }
 async function continueSession(id) {
  let s=stateSession(id);activeSession=id;
  if(s.campaignClosed){activeSession=null;return {session_id:id,outcome:'NO_IMPROVEMENT',reason:'Skill campaign already closed'};}
  if(s.paused)throw new BoundaryStop('session_reconciliation','Pinned map or pending operation requires explicit reconciliation');
  const ctx={sessionId:id,opportunityRef:s.opportunityRef??null,prepared:s,scope:s.scope};
  if(s.diagnostic){throw new BoundaryStop('diagnostic_reconciliation','Diagnostic evidence must be reconciled before a new session');}
  if(s.status==='prepared') {
   const child=existingReceipt(id,'create_child')??await mutate('create_child',ctx);
   const change=await model('makeChange',{...ctx,child},s.scope,id);controller.proposeChange(id,change);s=stateSession(id);
  }
  if(s.status==='changed') {
   for(let repairs=0;repairs<=profile.critic.max_repairs;repairs++) {
    const review=await model('reviewChange',{...ctx,change:stateSession(id).change},s.scope,id);
    if(controller.criticReview(id,review))break;
    if(repairs>=profile.critic.max_repairs||!capabilities.repairChange){activeSession=null;return {session_id:id,outcome:'critic_rejected'};}
    const repaired=await model('repairChange',{...ctx,review},s.scope,id);controller.retryCriticRevision(id,repaired);
   }
   s=stateSession(id);
  }
  if(s.status==='critic_passed') {
   const liveness=await model('checkLiveness',ctx,s.scope,id);
   controller.beginEvaluation(id,{livenessRef:liveness.evidence_ref??liveness.livenessRef});s=stateSession(id);
  }
  if(s.status==='evaluating') {
   const evaluated=existingReceipt(id,'request_qualification','component')??await mutate('request_qualification',{...ctx,change:s.change,stage:'component',method:s.scope==='improver'?'custodian_replay':'component'});
   if(!evaluated.qualification)throw new Error('Missing signed component qualification');
   if(s.scope==='improver'&&evaluated.replay?.custodian_held!==true)throw new Error('Improver requires protected custodian replay');
   const q=evaluated.qualification;
   if(q.verdict!=='QUALIFIED') {
    if(s.memoryAttemptId&&evaluated.evidence_ref) {
     controller.pinEvaluationEvidence(id,evaluated.evidence_ref);
     await controller.recordNegativeMemoryResult(id,q);
    }
    controller.recordNoProgress(id,{stronger:false});
    if(!terminal.has(stateSession(id).status))controller.finishSession(id,['NO_IMPROVEMENT','INVALID','ERROR'].includes(q.verdict)?q.verdict:'INVALID',{reason:'Independent qualification did not pass'});
    activeSession=null;return {session_id:id,outcome:stateSession(id).status};
   }
   if(!evaluated.evidence_ref)throw new Error('Qualification needs independent evidence');
   controller.pinEvaluationEvidence(id,evaluated.evidence_ref);await controller.verifyQualification(id,q,'component');
   await mutate('admit_child',{...ctx,qualification:q});await controller.admit(id,q);s=stateSession(id);
  }
  activeSession=null;
  if(s.standing==='rsi_sandbox') {
   await advance();if(!['A3','A4'].includes(controller.status().level))return {session_id:id,outcome:'qualified',standing:'rsi_sandbox'};
   const attempts=existingReceipt(id,'submit_factory_attempt')??await mutate('submit_factory_attempt',{...ctx,paired:true});
   if(s.scope==='improver'&&attempts.paired_confirmation)validatePairedConfirmation(attempts.paired_confirmation,{parentSkillRef:s.target.skill_ref,childSkillRef:controller.store.resolve(s.change.child_ref).payload.skill_ref});
   const confirmation=existingReceipt(id,'request_qualification','factory_confirmation')??await mutate('request_qualification',{...ctx,stage:'factory_confirmation',attempts});
   if(!confirmation.evidence_ref||!confirmation.qualification)throw new Error('Confirmation needs independent signed evidence');
   if(s.scope==='improver'&&confirmation.qualification.verdict!=='QUALIFIED') {
    controller.pinEvaluationEvidence(id,confirmation.evidence_ref,'factory_confirmation');
    await controller.recordNegativeMemoryResult(id,confirmation.qualification);
    return {session_id:id,outcome:confirmation.qualification.verdict,reason:'Independent paired sessions did not confirm improvement'};
   }
   controller.pinEvaluationEvidence(id,confirmation.evidence_ref,'factory_confirmation');await controller.verifyQualification(id,confirmation.qualification,'factory_confirmation');
   await controller.confirm(id,confirmation.qualification);s=stateSession(id);
  }
  if(s.standing==='factory-confirmed'){await mutate('promote',ctx);controller.promote(id);s=stateSession(id);}
  if(s.standing==='live_plans'&&!s.watchCompleted)return watchSession(s);
  return {session_id:id,outcome:s.status};
 }
 async function sessionCycle(opportunity,scope='factory') {
  const prepared=await model('prepareSession',{opportunity,scope},scope);
  if(prepared.scope!==scope)throw new Error('Prepared session scope mismatch');
  const authorized=opportunity.diagnosis?.authorized_component;
  if(authorized?.id&&(prepared.targetRef.id!==authorized.id||prepared.targetRef.sha256!==authorized.sha256))throw new Error('Session target differs from retained diagnosis authorization');
  const frozen={...prepared,symptom:opportunity.symptom};
  if(opportunity.memory_entry_id)frozen.memoryEntryId=opportunity.memory_entry_id;
  if(scope==='improver')frozen.supportingPolicyClauses=opportunity.supporting_policy_clauses;
  if(opportunity.opportunityRef)frozen.opportunityRef=opportunity.opportunityRef;
  if(opportunity.diagnosis?.new_diagnosis_ref)frozen.diagnosisRef=opportunity.diagnosis.new_diagnosis_ref;
  controller.startSession(frozen);return continueSession(prepared.id);
 }
 async function continueDiagnostic(s) {
  activeSession=s.id;
  if(s.paused)throw new BoundaryStop('diagnostic_reconciliation','Diagnostic session is paused');
  if(!s.opportunityRef||!s.experimentRequestRef)throw new BoundaryStop('diagnostic_reconciliation','Diagnostic session lacks frozen opportunity or request references');
  const original=controller.store.resolve(s.opportunityRef).payload;
  const result=existingReceipt(s.id,'submit_lab_experiment')??await mutate('submit_lab_experiment',{sessionId:s.id,requestRef:s.experimentRequestRef,stage:'diagnostic'});
  if(!result.visible_export_ref)throw new BoundaryStop('visible_evidence','Lab did not supply a development-visible evidence export');
  const evidence=await model('interpretResults',{opportunityRef:s.opportunityRef,visible_export_ref:result.visible_export_ref},'factory',s.id);
  const decision=diagnose(original,evidence,profile,ledger());
  decision.memory_entry_id=decision.decision==='START'?controller.recordMemoryDiagnosis(s.opportunityRef,decision.diagnosis):null;
  const finalRef=save('opportunity',{...decision,source_opportunity_ref:s.opportunityRef},[s.opportunityRef]);
  if(result.sound_diagnosis_evidence_ref)controller.recordSoundDiagnosis(s.opportunityRef,result.sound_diagnosis_evidence_ref);
  controller.finishSession(s.id,'NO_IMPROVEMENT',{reason:'Diagnostic experiment recorded; no reusable child changed',opportunityRef:finalRef});activeSession=null;
  await emit('opportunity',decision);opportunities.push(decision);
  return {decision,opportunityRef:finalRef};
 }
 async function reconcileOutstanding() {
  for(const op of Object.values(controller.status().operations))if(['intent','outcome_unknown','running','pending','queued'].includes(op.status)) {
   const receipt=await controller.reconcile(op.key,need('readOperation'));
   if(!complete(receipt.status))throw new BoundaryStop('operation_reconciliation',`Operation ${op.key} remains ${receipt.status}; no duplicate dispatched`);
  }
  for(const s of Object.values(controller.status().sessions))if(s.paused&&typeof s.pauseReason==='string'&&s.pauseReason.startsWith('Outstanding operation'))controller.resumeAfterOperationReconciliation(s.id);
 }
 try {
  if(!Number.isInteger(profile.workflow?.max_cycles)||profile.workflow.max_cycles<=0)throw new Error('Configured workflow.max_cycles required');
  await reconcileOutstanding();
  for(const s of Object.values(controller.status().sessions))if(s.standing==='rollback_pending'){await mutate('roll_back',{sessionId:s.id,scope:s.scope,prepared:s,reason:s.rollback.reason});controller.rollback(s.id,s.rollback.reason);}
  // Watch already-live children even if the budget has expired. The controller
  // only allows zero-cost rollback control actions in that situation.
  for(const s of Object.values(controller.status().sessions))if(s.standing==='live_plans'&&!s.watchCompleted)report.cycles.push(await watchSession(s));
  await advance();
  for(const s of Object.values(controller.status().sessions))if(s.diagnostic&&!terminal.has(s.status))await continueDiagnostic(s);
  for(const s of Object.values(controller.status().sessions))if(!s.campaignClosed&&((!terminal.has(s.status)&&!s.diagnostic)||s.standing==='factory-confirmed'||(s.standing==='rsi_sandbox'&&['A3','A4'].includes(controller.status().level))))report.cycles.push(await continueSession(s.id));
  for(let cycle=0;cycle<profile.workflow.max_cycles;cycle++) {
   if(signal?.aborted){report.reason='Cancelled at stop boundary';break;}
   const state=controller.status();
   if(!state.budget)throw new BoundaryStop('budget','A human budget is required');
   if(Date.parse(state.budget.expires_at)<=controller.now())throw new BoundaryStop('budget','Budget expired');
   await advance();
   if(controller.status().level==='A0')throw new BoundaryStop('read_runs','Source inspection remains A0; verified finished-run adapter is required');
   if(state.readiness.read_runs?.status!=='verified')throw new BoundaryStop('read_runs','Finished-run reading is not verified');
   const observed=observe(await need('readRuns')({finished_only:true,visibility:'development'}),profile);await emit('observed',observed);
   await emit('retirement_candidates',retirementCandidates(ledger(),profile));
   let worked=false;
   for(const op of rankOpportunities(observed.opportunities,ledger())) {
    const opRef=save('opportunity',op);
    let evidence=await model('diagnose',{opportunityRef:opRef});
    let decision=diagnose(op,evidence,profile,ledger());
    decision.memory_entry_id=decision.decision==='START'?controller.recordMemoryDiagnosis(opRef,decision.diagnosis):null;
    const decisionRef=save('opportunity',{...decision,source_opportunity_ref:opRef},[opRef]);
    if(decision.decision==='NEEDS_REVIEW'&&capabilities.designExperiment) {
     const request=freezeExperiment(await model('designExperiment',{opportunityRef:decisionRef}));
     const requestRef=save('experiment_request',request,[decisionRef]);
     const diagnostic=await model('prepareDiagnosticSession',{opportunityRef:decisionRef,requestRef});
     controller.startDiagnosticSession({...diagnostic,opportunityRef:decisionRef,experimentRequestRef:requestRef});
     const completed=await continueDiagnostic(stateSession(diagnostic.id));decision=completed.decision;decision.opportunityRef=completed.opportunityRef;
    }
    await emit('opportunity',decision);opportunities.push(decision);await advance();
    if(decision.decision!=='START') {
     if(['NO_ATTEMPT','REQUEST_NEW_CC','REPORT_INFEASIBLE'].includes(decision.decision)){const closed={...decision,closed_at:new Date(controller.now()).toISOString()};opportunities.push(closed);await emit('opportunity',closed);}
     continue;
    }
    if(!['A2','A3','A4'].includes(controller.status().level))continue;
    const result=await sessionCycle({...decision,opportunityRef:decision.opportunityRef??decisionRef});report.cycles.push(result);await emit('cycle',result);
    const closed={...decision,closed_at:new Date(controller.now()).toISOString(),session_id:result.session_id,outcome:result.outcome};opportunities.push(closed);await emit('opportunity',closed);worked=true;break;
   }
   if(!worked&&['A2','A3','A4'].includes(controller.status().level)) {
    const current=controller.status();
    const campaign=controller.skillCampaign(controller.activeSkills(skillRefs));
    if(campaign.status==='open'){report.cycles.push(await sessionCycle(campaign,'improver'));worked=true;}
   }
   if(!worked){report.reason=observed.reason??'No eligible opportunity at the current autonomy level';break;}
   if(cycle===profile.workflow.max_cycles-1)report.reason='Configured cycle limit reached';
  }
 } catch(error) {
  report.boundary=error.boundary??null;report.reason=error.message;report.error_code=error.code??'WORKFLOW_ERROR';
  if(activeSession){const s=stateSession(activeSession),pending=Object.values(controller.status().operations).some(o=>o.sessionId===activeSession&&!complete(o.status));if(pending)controller.pauseForStaleMap(activeSession,'Outstanding operation must be reconciled before work resumes');else if(s&&!terminal.has(s.status))controller.finishSession(activeSession,error.code==='BOUNDARY_UNAVAILABLE'?'UNEVALUATED_CANDIDATE':'ERROR',{reason:error.message});}
 }
 return report;
}
