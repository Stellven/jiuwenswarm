import { createMemory } from '../memory/index.js';
import { createMemoryIntake } from '../memory/intake.js';
import { sameRef } from '../adapters/index.js';
import { ensure } from './errors.js';
import { canonicalJSON, digest, deepFreeze } from '../records/index.js';

const same = (a, b) => canonicalJSON(a) === canonicalJSON(b);
const causeClasses = new Set(['implementation', 'harness', 'upstream_input', 'binding_composition', 'verifier', 'missing_cc']);
const aliases = {verifier_defect:'verifier', missing_capability:'missing_cc'};
const provenanceFields = ['cc','verifier','planner','library_workflow','rsi_skills','rsi_code','policy_version','model','machine','telemetry_window'];

function verifyIntakeAssessment(controller, { intakeId, intake, modelResultRef, modelResult, assessment }) {
  const receipt = modelResult.payload.content;
  if (modelResult.payload.artifact_type !== 'codex_model_receipt' ||
      assessment.payload.artifact_type !== 'rsi_memory_assessment' ||
      receipt?.outcome !== 'completed' || typeof receipt.key !== 'string' ||
      ![receipt.binding_sha256, receipt.raw_receipt_sha256, receipt.capture_sha256].every(hash=>typeof hash==='string'&&/^[a-f0-9]{64}$/.test(hash)) ||
      modelResult.id !== `codex_receipt/${receipt.raw_receipt_sha256}` ||
      !receipt.result || typeof receipt.result !== 'object' || !receipt.usage ||
      !same(assessment.payload.content, receipt.result)) return false;
  const invocations = controller.state.modelInvocations ?? {};
  const call = Object.hasOwn(invocations, receipt.key) ? invocations[receipt.key] : null;
  if (!call || call.status !== 'completed' || call.completion?.outcome !== 'completed' ||
      call.model !== receipt.model || call.role !== modelResult.producer.role ||
      !sameRef(call.completion.resultRef, modelResultRef) || !same(call.completion.usage, receipt.usage)) return false;
  if (!intake.evidenceRefs.every(ref => call.contextRefs.some(input => sameRef(input, ref)) &&
      assessment.refs.some(input => sameRef(input, ref)))) return false;
  const contextRefs = [...call.contextRefs, ...(call.skillRef ? [call.skillRef] : [])];
  if (!same(modelResult.refs, contextRefs)) return false;
  const events = controller.store.events();
  const retained = events.find(event => event.type === 'rsi_memory_intake' && event.payload.factory_id === controller.factoryId &&
    event.payload.action === 'retained' && event.payload.intake.id === intakeId);
  const intent = events.find(event => event.type === 'model_invocation_intent' && event.payload.key === receipt.key &&
    event.payload.context_sha256 === call.context_sha256 && sameRef(event.payload.budgetRef, call.budgetRef));
  return Boolean(retained && intent && intent.seq > retained.seq &&
    events.some(event => event.seq > intent.seq && event.type === 'model_invocation_receipt' &&
      event.payload.key === receipt.key && event.payload.outcome === 'completed' &&
      sameRef(event.payload.budget_ref, call.budgetRef) && sameRef(event.payload.resultRef, modelResultRef) &&
      same(event.payload.usage, receipt.usage)));
}

/** Trusted-host integration. Never pass this object or its writer to model capabilities. */
export class MemoryIntegration {
  #controller;
  #memory;
  #intake;
  constructor(controller) {
    this.#controller = controller;
    this.#memory = createMemory({store:controller.store, factoryId:controller.factoryId, now:()=>controller.now(),
      verifyOutcome:({qualification, evidenceRef, attempt})=>{
        const session = controller.state.sessions[attempt.sessionId];
        return !!session && Object.values(session.verifiedQualifications ?? {}).some(v=>
          v.digest === digest(qualification) && same(v.qualification.evidence_ref, evidenceRef));
      },
      verifyMergeReview:review=>controller.boundary?.verifyMemoryMergeReview?.(review)===true
    });
    this.#intake = createMemoryIntake({store:controller.store, factoryId:controller.factoryId, now:()=>controller.now(),
      verifyAssessment:record=>verifyIntakeAssessment(controller,record)
    });
  }
  provenance(session) {
    if(session?.memoryProvenance)return session.memoryProvenance;
    const current = this.#controller.state.memoryProvenance ?? {};
    return {...Object.fromEntries(provenanceFields.map(k=>[k,current[k] ?? null])),
      ...(session ? {policy_version:session.policyRef, rsi_skills:session.improverRefs,target_ref:session.targetRef} : {})};
  }
  read(role, options={}) {
    return this.#memory.read({...options, role, currentProvenance:target=>({...this.provenance(),target_ref:this.#controller.state.memoryTargetRefs?.[target.name]??null})});
  }
  diagnose(opportunityRef, diagnosis) {
    const c=this.#controller, opportunity=c.store.resolve(opportunityRef);
    ensure(opportunity.factory_id===c.factoryId && opportunity.kind==='opportunity' && opportunity.visibility==='development',
      'MEMORY_DIAGNOSIS_REQUIRED','Memory requires a visible retained opportunity');
    const causeClass=aliases[diagnosis.attribution] ?? diagnosis.attribution;
    // An unresolved investigation is not a diagnosed root cause.
    if(!causeClasses.has(causeClass) || !diagnosis.mechanism) return null;
    const targetRef=diagnosis.authorized_component ?? opportunity.payload.target_ref;
    ensure(targetRef,'MEMORY_TARGET_REQUIRED','A diagnosed cause needs its exact target');
    const record=c.store.resolve(targetRef);
    ensure(record.factory_id===c.factoryId && record.kind==='target'&&record.visibility==='development','MEMORY_TARGET_REQUIRED','Memory target must be visible and belong to this factory');
    const target={kind:record.payload.target_kind==='workflow'?'planner':record.payload.target_kind ?? 'cc', name:record.payload.object_id};
    let id=diagnosis.memory_entry_id ?? this.#memory.findCause({causeClass,target,rootCause:diagnosis.mechanism});
    c._commit(()=>{
      if(id) id=this.#memory.citeCause(id,{causeClass,target,opportunityRef});
      else {
        id=`mem/${digest({factory:c.factoryId,causeClass,target,rootCause:diagnosis.mechanism})}`;
        const found=this.#memory.read({role:'orchestrator'}).find(e=>e.id===id);
        if(found) id=this.#memory.citeCause(id,{causeClass,target,opportunityRef});
        else this.#memory.openCause({id,causeClass,target,rootCause:diagnosis.mechanism,
          opportunityRef,provenance:this.provenance()});
      }
    });
    return id;
  }
  validateSession(input,target) {
    if(!input.memoryEntryId) return;
    const entry=this.read('orchestrator').find(e=>e.id===input.memoryEntryId);
    ensure(entry,'MEMORY_CAUSE_REQUIRED','Session must cite an existing cause');
    if(input.scope!=='improver') ensure(entry.target.name===target.object_id,'MEMORY_TARGET_MISMATCH','Cause belongs to another target');
  }
  registerChange(session, change) {
    if(!session.memoryEntryId) return; // Historical/legacy adapter sessions are never backfilled.
    session.memoryAttemptId=this.#memory.registerAttempt({causeId:session.memoryEntryId,
      sessionId:session.id,childRef:change.child_ref,change:change.statement ?? change.hypothesis,
      rationale:change.hypothesis,prediction:{
        willFix:change.predictions.will_fix ?? change.predictions.affected ?? [],
        mustNotBreak:change.predictions.must_not_break ?? change.predictions.preserves ?? change.predictions.success_habits ?? []},
      mechanism:change.mechanism ?? change.hypothesis,revisit:change.revisit,
      provenance:this.provenance(session),...(session.opportunityRef?{opportunityRef:session.opportunityRef}:{})});
  }
  begin(session) { if(session.memoryAttemptId) this.#memory.beginAttempt(session.memoryAttemptId); }
  ledger(session,eventId) {
    if(session.memoryAttemptId) this.#memory.recordLedger(session.memoryAttemptId,eventId,{
      reached:session.standing==='live_plans'?'live':session.standing==='rsi_sandbox'?'fresh_runs':
        session.evidencePins?.component||session.status==='evaluating'?'evaluation':session.livenessRef?'liveness':'critic_review'});
  }
  outcome(session,qualification) {
    if(!session.memoryAttemptId) return;
    const accepted=this.#memory.recordVerifiedOutcome(session.memoryAttemptId,{qualification,
      evidenceRef:qualification.evidence_ref});
    const attribution=qualification.memory_skill_attribution;
    if(attribution&&accepted.causeConsistent===true&&qualification.memory_cause_id===session.memoryEntryId&&qualification.memory_attempt_id===session.memoryAttemptId) {
      ensure(typeof attribution.skill_name==='string'&&typeof attribution.symptom==='string'&&attribution.symptom.trim()&&
        session.improverRefs.some(ref=>same(ref,attribution.skill_ref)), 'INVALID_SKILL_ATTRIBUTION','Signed skill attribution must identify a skill actually pinned by this session');
      const skill=this.#controller.store.resolve(attribution.skill_ref);
      ensure(skill.kind==='artifact'&&skill.payload.artifact_type==='rsi_skill'&&skill.payload.content.name===attribution.skill_name,
        'INVALID_SKILL_ATTRIBUTION','Signed skill attribution names another skill');
      const qualificationDigest=digest(qualification);
      if(!this.#controller.store.ledger().some(row=>row.qualification_digest===qualificationDigest))
        this.#controller._ledger(session,'memory_evidence','Independent referee skill attribution',{
          skill_name:attribution.skill_name,skill_ref:attribution.skill_ref,skill_content_sha256:skill.payload.content.sha256,
          symptom:attribution.symptom,qualification_digest:qualificationDigest});
    }
  }
  correctCause(id,correction) {return this.#memory.correctCause(id,correction);}
  correctAttempt(id,correction) {return this.#memory.correctAttempt(id,correction);}
  merge(ids,details) {return this.#memory.mergeCauses(ids,details);}
  retainIntake(input) {return this.#intake.retain(input);}
  attachIntakeAssessment(input) {return this.#intake.attachAssessment(input);}
  readIntake(role,options={}) {return this.#intake.read({...options,role});}
  intakeContextRefs() {
    return this.readIntake('orchestrator').flatMap(intake=>[
      ...intake.evidenceRefs, ...intake.assessments.flatMap(item=>[item.modelResultRef,item.assessmentRef])
    ]);
  }
  context(role,{targetName,excludedOpportunityRefs=[],excludedSessionIds=[],excludedIntakeIds=[],purpose}={}) {
    return deepFreeze({entries:this.read(role,{targetName,excludedOpportunityRefs,excludedSessionIds,purpose}),
      pendingIntakes:this.readIntake(role,{purpose,excludedIntakeIds}),
      rules:'Policy overrides memory. Cite or open a root cause; retain all attempts. Only current referee_confirmed entries are evidence. Pending intake and model assessments are unconfirmed. Register will_fix and must_not_break predictions before Lab work. Outcomes come only from verified Lab/referee evidence. Revisit a tested mechanism only with new evidence, dependencies or mechanism.'});
  }
}
