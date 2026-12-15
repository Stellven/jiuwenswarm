import {pinFactoryContext} from '../skills/factory-context.js';
import { ensure } from './errors.js';
import { canonicalJSON, deepFreeze, validateReference, digest, createRecord } from '../records/index.js';
import { sameRef, validateMutationRequest, validateReceipt } from '../adapters/index.js';
import { MemoryIntegration } from './memory-integration.js';
import { normalizeMemoryProvenance } from '../memory/index.js';
import { resolveSkillRef, resolveActiveSkills, validateSkillRevision } from '../skills/index.js';
import { selectImproverCampaign, validateImproverProbation, validatePairedConfirmation } from '../workflow/improver.js';
import { evaluateOpportunity } from '../workflow/evidence.js';
const CLOSED = new Set(['QUALIFIED','critic_rejected','NO_IMPROVEMENT','INVALID','ERROR','CANCELLED','SECURITY_HALTED','UNEVALUATED_CANDIDATE']);
const RESOURCES=['spark_time_h','tokens','model_calls','hidden_loop_queries'];
const LEVELS=['A0','A1','A2','A3','A4'];
const OP_LEVEL={create_child:2,request_qualification:2,admit_child:2,submit_factory_attempt:3,promote:3,roll_back:0,submit_lab_experiment:1,cancel_operation:0};
const clone=v=>structuredClone(v);
const same=(a,b)=>canonicalJSON(a)===canonicalJSON(b);
const pathKey=p=>{ ensure(typeof p==='string' && p.length && !/^(?:[A-Za-z]:|[\\/])/.test(p),'PROTECTED_PATH','Path must be relative'); const s=p.replaceAll('\\','/').toLowerCase(); ensure(!s.split('/').some(x=>x==='..'||x==='.'||!x||x.includes(':')),'PROTECTED_PATH','Unsafe path'); return s; };
const inside=(p,root)=>p===root||p.startsWith(root+'/');
const SESSION_INPUTS=new Set(['id','scope','targetRef','profileRef','mapRef','policyRef','adapterRef','improverRefs','symptom','opportunityRef','diagnosisRef','memoryEntryId','supportingPolicyClauses','map_dependencies','experimentRequestRef']);
const sessionInput=input=>{ensure(input&&Object.keys(input).every(k=>SESSION_INPUTS.has(k)),'UNTRUSTED_SESSION_STATE','Session input cannot seed controller-owned state');return input;};
export class Controller {
  #memory;
  constructor({store,profile,factoryId,now=()=>Date.now(),boundary}) {
    ensure(store && profile && factoryId,'INVALID_INPUT','Store, profile and factory required');
    this.store=store; this.profile=deepFreeze(clone(profile)); this.factoryId=factoryId; this.now=now; this.boundary=boundary;
    this.state={factoryId,level:'A0',readiness:{},sessions:{},operations:{},budget:null,lifetimeQueries:0,splitUses:{},track:{},soundDiagnoses:[]};
    for(const event of store.events()) if(event.type==='controller_state' && event.payload.factoryId===factoryId) this.state=clone(event.payload);
    this.#memory=new MemoryIntegration(this);
  }
  status() { return deepFreeze(clone(this.state)); }
  refresh() {
    const latest=this.store.events({type:'controller_state'}).findLast(event=>event.payload.factoryId===this.factoryId);
    if(latest)this.state=clone(latest.payload);
    return this.status();
  }
  _commit(fn) { const previous=this.state; this.state=clone(previous); try { const result=this.store.transaction(()=>{const latest=this.store.events().filter(e=>e.type==='controller_state'&&e.payload.factoryId===this.factoryId).at(-1);ensure(!latest||same(latest.payload,previous),'STALE_CONTROLLER','Another controller committed state; reopen and reconcile before retry'); const v=fn(); this.store.appendEvent('controller_state',this.state); return v; }); return result; } catch(e) {this.state=previous; throw e;} }
  _budget() { const b=this.state.budget; ensure(b,'BUDGET_REQUIRED','A human budget is required'); ensure(Date.parse(b.expires_at)>this.now(),'BUDGET_EXPIRED','Budget expired'); return b; }
  _session(id) { const s=this.state.sessions[id]; ensure(s,'UNKNOWN_SESSION','Session not found'); return s; }
  _level(n) { ensure(LEVELS.indexOf(this.state.level)>=n,'AUTONOMY_REQUIRED',`Requires ${LEVELS[n]}`); }
  _verified(op) { ensure(this.state.readiness[op]?.status==='verified','OPERATION_UNVERIFIED',`${op} is not verified`); }
  _ledger(s,outcome,reason,extra={}) { const id=this.store.appendEvent('ledger',{factory_id:this.factoryId,session_id:s.id,target_ref:s.targetRef,change:s.change??null,outcome,reason,costs:clone(s.spent),policy_ref:s.policyRef,memory_entry_id:s.memoryEntryId??null,memory_attempt_id:s.memoryAttemptId??null,recorded_at:new Date(this.now()).toISOString(),...extra});this.#memory.ledger(s,id); }
  readOpportunityReproduction(ref) {
    if (!ref) return null;
    const record = this.store.resolve(ref);
    if (record.factory_id !== this.factoryId || record.visibility !== 'development' ||
        !['lab','referee','custodian'].includes(record.producer.role)) return null;
    const proof = record.kind === 'evidence_bundle' ? record.payload.opportunity_reproduction
      : record.kind === 'artifact' && record.payload.artifact_type === 'rsi_opportunity_reproduction' ? record.payload.content : null;
    if (!proof) return null;
    const pins = [proof.parent_ref, proof.environment_ref, proof.inputs_ref];
    if (!pins.every(pin => pin && record.refs.some(ref => sameRef(ref,pin)))) return null;
    for (const pin of pins) {
      const dependency = this.store.resolve(pin);
      if (dependency.factory_id !== this.factoryId || dependency.visibility !== 'development') return null;
    }
    return {ref,producer:record.producer,visibility:record.visibility,payload:proof};
  }
  openObservedOpportunity(candidate, reproductionRef, costs = {}) {
    const prepared=this._observedOpportunity(candidate,reproductionRef,costs);
    if (!prepared.record) return {decision:prepared.decision,ref:prepared.ref};
    const ref=this._commit(()=>this._retainObservedOpportunity(prepared));
    return {decision:prepared.decision,ref};
  }
  _observedOpportunity(candidate, reproductionRef, costs) {
    const target = this.store.resolve(candidate.target_ref);
    ensure(target.kind==='target'&&target.factory_id===this.factoryId&&target.visibility==='development',
      'INVALID_OBSERVATION_TARGET','Observation needs the exact visible factory target');
    if (target.payload.target_kind === 'verifier') {
      return {decision:{...candidate,status:'candidate',decision:'NEEDS_REVIEW',
        reason:'Verifier opportunities require confirmed memory, a Verifier request or human escalation'},ref:null};
    }
    let headroomMinimum;
    if (candidate.profile_ref) {
      const targetProfile = this.store.resolve(candidate.profile_ref);
      const m2Profile = targetProfile.kind==='artifact' && targetProfile.payload.artifact_type==='m2_opportunity_profile'
        && sameRef(targetProfile.payload.content?.parent_ref,candidate.target_ref);
      ensure((targetProfile.kind==='target_profile'||m2Profile)&&targetProfile.factory_id===this.factoryId&&targetProfile.visibility==='development',
        'INVALID_OBSERVATION_PROFILE','Observation needs the exact visible target profile');
      headroomMinimum = m2Profile ? targetProfile.payload.content.headroom_minimum
        : targetProfile.payload.headroom_minimum ?? targetProfile.payload.opportunity?.headroom_minimum;
      ensure(Number.isFinite(headroomMinimum)&&headroomMinimum>=0&&headroomMinimum<=1,
        'INVALID_OBSERVATION_PROFILE','The frozen target profile must specify a headroom minimum');
    }
    const existing = this.state.opportunityOpenings?.[candidate.id];
    const reproduction = this.readOpportunityReproduction(reproductionRef === undefined ? existing?.reproductionRef : reproductionRef);
    const decision = evaluateOpportunity(candidate,{reproduction,headroomMinimum,budget:{...costs,state:this.state,now:this.now()}},this.profile);
    if (decision.status !== 'open') return {decision,ref:null};
    if (existing) return {decision,ref:existing.ref};
    const refs = [candidate.target_ref,candidate.environment_ref,reproduction.ref,decision.opening.budget.budget_ref];
    for (const optional of [candidate.profile_ref,candidate.inspection_ref,...(candidate.evidence_refs ?? [])]) {
      if (!optional || refs.some(ref => sameRef(ref,optional))) continue;
      const record = this.store.resolve(optional);
      ensure(record.factory_id===this.factoryId&&record.visibility==='development',
        'INVALID_OBSERVATION_REFERENCE','Opportunity evidence must be visible in the current factory');
      refs.push(optional);
    }
    return {decision,ref:null,reproductionRef:reproduction.ref,record:createRecord({
      id:`opened/${digest([this.factoryId,candidate.id])}`,kind:'opportunity',factory_id:this.factoryId,
      created_at:new Date(this.now()).toISOString(),payload:decision,refs
    })};
  }
  _retainObservedOpportunity(prepared) {
    if (!prepared.record) return prepared.ref;
    const ref=this.store.put(prepared.record);
    this.state.opportunityOpenings ??= {};
    this.state.opportunityOpenings[prepared.decision.id]={ref,reproductionRef:prepared.reproductionRef};
    return ref;
  }
  finishObservedOpportunity({operationKey,candidate,reproductionRef,sessionCost,outcome,retain}) {
    const op=this.state.operations[operationKey];
    ensure(op?.operation==='submit_lab_experiment'&&['completed','failed','cancelled'].includes(op.status),
      'OUTCOME_UNKNOWN','A terminal Lab operation is required');
    const s=this._session(op.sessionId);
    ensure(s.diagnostic&&!CLOSED.has(s.status)&&same(s.targetRef,candidate.target_ref),
      'WRONG_TRANSITION','An active diagnostic session for the candidate is required');
    ensure(!reproductionRef||op.status==='completed','WRONG_TRANSITION','Reproduction evidence needs a completed operation');
    ensure(['UNEVALUATED_CANDIDATE','ERROR','CANCELLED','INVALID'].includes(outcome),
      'WRONG_TRANSITION','Invalid diagnostic outcome');
    // Dispatch has already reserved the diagnosis cost. Count this session as
    // the existing diagnosis when checking capacity for a subsequent session.
    const diagnosisCost=Object.fromEntries(RESOURCES.map(key=>[key,0]));
    const prepared=this._observedOpportunity(candidate,reproductionRef,{diagnosisCost,sessionCost,sessionId:s.id});
    return this._commit(()=>{
      const ref=this._retainObservedOpportunity(prepared);
      const result=retain(prepared.decision,ref);
      const current=this._session(s.id);
      current.status=outcome;
      current.closedAt=new Date(this.now()).toISOString();
      current.result=clone(result);
      return deepFreeze(clone(result));
    });
  }
  noteDiagnosticPoll(key,status,reason) {
    const op=this.state.operations[key];
    ensure(op?.workerManaged,'UNKNOWN_OPERATION','A worker-owned diagnostic operation is required');
    if(op.status!==status || CLOSED.has(this._session(op.sessionId).status)) return;
    const note=reason?{status,reason}:null;
    if(same(note,op.pollNote??null)) return;
    this._commit(()=>{this.state.operations[key].pollNote=note;});
  }
  // These configuration/write methods are trusted-host APIs, never model tools.
  setMemoryProvenance(provenance,targets={}) {
    provenance=normalizeMemoryProvenance(provenance);
    for(const [name,ref] of Object.entries(targets)){const target=this.store.resolve(ref);ensure(target.factory_id===this.factoryId&&target.kind==='target'&&target.payload.object_id===name,'MEMORY_TARGET_MISMATCH','Current memory targets must name exact factory objects');}
    this._commit(()=>{this.state.memoryProvenance=clone(provenance);this.state.memoryTargetRefs=clone(targets);});
  }
  readMemory(role='orchestrator',options={}) {return this.#memory.read(role,options);}
  memoryContext(role,options={}) {return this.#memory.context(role,options);}
  retainMemoryIntake(input) {return this._commit(()=>this.#memory.retainIntake(input));}
  attachMemoryIntakeAssessment(input) {return this._commit(()=>this.#memory.attachIntakeAssessment(input));}
  readMemoryIntake(role='orchestrator',options={}) {return this.#memory.readIntake(role,options);}
  recordMemoryDiagnosis(opportunityRef,diagnosis) {return this.#memory.diagnose(opportunityRef,diagnosis);}
  correctMemoryCause(id,correction) {ensure(!Object.values(this.state.sessions).some(s=>s.memoryEntryId===id&&!CLOSED.has(s.status)),'MEMORY_CAUSE_IN_USE','Close the active session before correcting its cause');return this._commit(()=>this.#memory.correctCause(id,correction));}
  correctMemoryAttempt(id,correction) {return this._commit(()=>this.#memory.correctAttempt(id,correction));}
  mergeMemoryCauses(ids,details) {ensure(!Object.values(this.state.sessions).some(s=>ids.includes(s.memoryEntryId)&&!CLOSED.has(s.status)),'MEMORY_CAUSE_IN_USE','Close active sessions before merging their causes');return this._commit(()=>this.#memory.merge(ids,details));}
  activeSkills(baseline) {return resolveActiveSkills(this.store,{baseline,activeRefs:this.state.activeSkillRefs??{},factoryId:this.factoryId});}
  _checkActiveSkillPins(refs) {
    for(const [name,active] of Object.entries(this.state.activeSkillRefs??{})) {
      const matches=refs.filter(ref=>{const record=this.store.resolve(ref);return record.kind==='artifact'&&record.payload.artifact_type==='rsi_skill'&&record.payload.content.name===name;});
      ensure(matches.length===1&&same(matches[0],active),'STALE_SKILL_PIN','New sessions must pin the active skill exactly once');
    }
  }
  skillCampaign(skillRefs) {
    const closedSessions=Object.values(this.state.sessions).filter(s=>!s.iteration&&CLOSED.has(s.status));
    return selectImproverCampaign({ledger:this.store.events().filter(e=>e.type==='ledger'&&e.payload.factory_id===this.factoryId),
      opportunities:closedSessions.filter(s=>s.opportunityRef).map(s=>({id:this.store.resolve(s.opportunityRef).payload.id??digest(this.store.resolve(s.opportunityRef).payload),closed_at:s.closedAt??null})),
      closedSessions,profile:this.profile,level:this.state.level,
      activeCampaigns:Object.values(this.state.sessions).filter(s=>s.scope==='improver'&&!s.campaignClosed&&(!CLOSED.has(s.status)||(['rsi_sandbox','factory-confirmed','live_plans'].includes(s.standing)&&!s.watchCompleted))),
      skillRefs,memoryEntries:this.readMemory('orchestrator')});
  }
  setBudget(payload,{role}={}) {
    ensure(role==='human','BUDGET_WRITE_FORBIDDEN','Only the human may set or extend a budget');
    ensure(payload && typeof payload.id==='string' && Date.parse(payload.expires_at)>this.now(),'INVALID_BUDGET','Budget identity and future expiry required');
    for(const k of ['spark_time_h','tokens','model_calls','concurrent_sessions']) ensure(Number.isFinite(payload[k]) && payload[k]>=0,'INVALID_BUDGET',`Invalid ${k}`);
    ensure(Number.isInteger(payload.concurrent_sessions) && payload.concurrent_sessions>0 && LEVELS.includes(payload.autonomy_level_ceiling),'INVALID_BUDGET','Concurrency and ceiling required');
    ensure(payload.improver_share>=0 && payload.improver_share<=1,'INVALID_BUDGET','Invalid improver share');
    for(const k of ['per_session','lifetime']) ensure(Number.isInteger(payload.hidden_loop_queries?.[k]) && payload.hidden_loop_queries[k]>=0,'INVALID_BUDGET','Hidden query limits required');
    if(payload.model_budget_mode!==undefined) {
      ensure(payload.model_budget_mode==='post_call_usage'&&['codex_cli_invocations','agent_invocations'].includes(payload.model_calls_unit),'INVALID_BUDGET','Post-call mode requires explicit invocation units');
      for(const key of ['max_invocation_seconds','max_context_bytes','max_output_bytes'])ensure(Number.isSafeInteger(payload.post_call?.[key])&&payload.post_call[key]>0,'INVALID_BUDGET',`Positive post_call.${key} required`);
      ensure(Number.isSafeInteger(payload.tokens)&&Number.isSafeInteger(payload.model_calls),'INVALID_BUDGET','Post-call token and invocation allowances must be safe integers');
    }
    const prior=this.state.budget;
    const activeTokenPeriod=prior?.budget_unit==='codex_tokens' && Date.parse(prior.expires_at)>this.now();
    if(payload.budget_unit==='codex_tokens') {
      ensure(payload.model_budget_mode==='post_call_usage' && payload.model_calls===0 && payload.spark_time_h===0,
        'INVALID_BUDGET','A Codex token allowance requires measured usage and grants only Codex tokens');
    }
    if(activeTokenPeriod) {
      ensure(payload.budget_unit==='codex_tokens' && payload.expires_at===prior.expires_at &&
        payload.starts_at===prior.starts_at && payload.tokens>=prior.spent.tokens,
      'INVALID_BUDGET','An active Codex period keeps its unit, deadline and previously consumed tokens');
    }
    ensure(!prior || payload.id!==prior.id,'IMMUTABLE_BUDGET','Replacement budget needs a new identity');
    ensure(!this._pendingModelInvocation(),'BUDGET_REPLACEMENT_BLOCKED','Resolve model invocation outcomes before replacing budget');
    ensure(!Object.values(this.state.operations).some(op=>['intent','outcome_unknown','submitted','running','pending'].includes(op.status))&&!Object.values(this.state.sessions).some(s=>!CLOSED.has(s.status)),'BUDGET_REPLACEMENT_BLOCKED','Resolve operations and close sessions before replacing budget');
    return this._commit(()=>{
      this.state.budgetHistory??={};
      if(prior)this.state.budgetHistory[prior.id]=clone(prior);
      this.state.budgetRef=this.store.put(createRecord({id:payload.id,kind:'budget',factory_id:this.factoryId,
        producer:{role:'human',skills:[],models:[]},payload:clone(payload)}));
      const empty=()=>Object.fromEntries(RESOURCES.map(key=>[key,0]));
      this.state.budget={...clone(payload),spent:activeTokenPeriod?clone(prior.spent):empty(),
        partitions:activeTokenPeriod?clone(prior.partitions):{factory:empty(),improver:empty()}};
    });
  }
  _pendingModelInvocation() { return Object.values(this.state.modelInvocations??{}).some(call=>['intent','outcome_unknown'].includes(call.status)); }
  beginModelInvocation({key,model,contextRefs,skillRef=null,scope='factory',sessionId=null,role='orchestrator',actorIdentity=null,deadline,limits,tokenEstimate}) {
    ensure(typeof key==='string'&&key.length&&!['__proto__','prototype','constructor'].includes(key),'INVALID_INPUT','Model invocation key required');
    ensure(!Object.hasOwn(this.state.modelInvocations??{},key),'MODEL_REPLAY_REQUIRED','Invocation already committed; reconcile its recorded outcome, never relaunch');
    const b=this._budget();
    ensure(b.model_budget_mode==='post_call_usage'&&['codex_cli_invocations','agent_invocations'].includes(b.model_calls_unit),'MODEL_BUDGET_MODE_REQUIRED','Explicit human post-call usage budget required');
    ensure(!this._pendingModelInvocation(),'MODEL_OUTCOME_UNKNOWN','Resolve outstanding model invocation before new work');
    ensure(typeof model==='string'&&model.trim().length&&['factory','improver'].includes(scope),'INVALID_INPUT','Model and budget scope required');
    ensure(['orchestrator','proposer','critic'].includes(role),'MODEL_CONTEXT_FORBIDDEN','Only development model roles are supported');
    ensure(role==='orchestrator'||sessionId,'UNFROZEN_SESSION','Proposer and critic invocations require a frozen session');
    if(role!=='orchestrator')this._level(2);
    ensure(Array.isArray(contextRefs),'INVALID_INPUT','Immutable model context references required');
    const context=this.buildContext(role,contextRefs),skill=skillRef?this.store.resolve(skillRef):null;
    for(const record of [...context,...(skill?[skill]:[])])ensure(record.factory_id===this.factoryId&&record.visibility==='development','MODEL_CONTEXT_FORBIDDEN','Model context must be development-visible records of this factory');
    const contextJSON=canonicalJSON({context,skill}),contextBytes=Buffer.byteLength(contextJSON,'utf8');
    ensure(contextBytes<=b.post_call.max_context_bytes,'MODEL_CONTEXT_LIMIT','Pinned model context exceeds authorized bytes');
    ensure(Number.isSafeInteger(limits?.timeout_ms)&&limits.timeout_ms>0&&limits.timeout_ms<=b.post_call.max_invocation_seconds*1000&&Number.isSafeInteger(limits?.max_output_bytes)&&limits.max_output_bytes>0&&limits.max_output_bytes<=b.post_call.max_output_bytes,'MODEL_INVOCATION_LIMIT','Invocation limits exceed human grant');
    const started=this.now(),end=Date.parse(deadline);
    ensure(Number.isFinite(end)&&end>started&&end<=started+limits.timeout_ms&&end<=Date.parse(b.expires_at),'DEADLINE_EXCEEDED','Invocation deadline must fit timeout and budget expiry');
    const session=sessionId?this._session(sessionId):null;
    if(session){ensure(!session.iteration,'AUTONOMY_REQUIRED','Private screening uses its own bounded prepaid attempt path');ensure(!CLOSED.has(session.status)&&!session.paused&&session.scope===scope,'SESSION_CLOSED','Model invocation requires an active matching session');if(role!=='orchestrator')ensure(session.diagnostic!==true,'AUTONOMY_REQUIRED','Diagnostic sessions cannot authorize proposer or critic roles');this._pins(session);if(skillRef)ensure(session.improverRefs.some(ref=>same(ref,skillRef)),'UNFROZEN_SESSION','Model skill must match pinned session');if(role!=='orchestrator')ensure(typeof actorIdentity==='string'&&actorIdentity===session.profile.actor_identities[role],'MODEL_ACTOR_MISMATCH','Model actor must match frozen session role');}
    const share=scope==='improver'?b.improver_share:1-b.improver_share;
    ensure(b.spent.tokens<b.tokens&&b.partitions[scope].tokens<b.tokens*share,'BUDGET_EXHAUSTED','Post-call token stop threshold reached');
    if(b.budget_unit==='codex_tokens') {
      ensure(Number.isSafeInteger(tokenEstimate)&&tokenEstimate>0,'UNKNOWN_COST','A positive Codex token estimate is required');
      ensure(tokenEstimate<=Math.min(b.tokens-b.spent.tokens,b.tokens*share-b.partitions[scope].tokens),
        'BUDGET_EXHAUSTED','The remaining token allowance cannot cover the estimated invocation');
    }
    this._commit(()=>{
      const charged=sessionId?this._session(sessionId):{scope,spent:Object.fromEntries(RESOURCES.map(k=>[k,0]))};
      this._reserve(charged,{spark_time_h:0,tokens:0,model_calls:1,hidden_loop_queries:0},[],true);
      const intent={key,model,contextRefs:clone(contextRefs),skillRef:clone(skillRef),scope,sessionId,role,actorIdentity,deadline,limits:clone(limits),budgetRef:clone(this.state.budgetRef),budgetId:b.id,context_bytes:contextBytes,context_sha256:digest(contextJSON),status:'intent',started_at:new Date(started).toISOString()};
      if(b.budget_unit==='codex_tokens')intent.token_estimate=tokenEstimate;
      this.state.modelInvocations??={};this.state.modelInvocations[key]=intent;
      this.store.appendEvent('model_invocation_intent',intent);
    });
    return deepFreeze(clone(this.state.modelInvocations[key]));
  }
  completeModelInvocation(key,{usage,resultRef=null,outcome}={}) {
    const call=this.state.modelInvocations?.[key];ensure(call&&Object.hasOwn(this.state.modelInvocations,key),'UNKNOWN_MODEL_INVOCATION','Unknown model invocation');
    ensure(['completed','invalid'].includes(outcome),'INVALID_MODEL_USAGE','Explicit completed or invalid outcome required');
    for(const field of ['input_tokens','cached_input_tokens','output_tokens'])ensure(Number.isSafeInteger(usage?.[field])&&usage[field]>=0,'INVALID_MODEL_USAGE',`Nonnegative integer ${field} required`);
    ensure(usage.cached_input_tokens<=usage.input_tokens&&Number.isSafeInteger(usage.input_tokens+usage.output_tokens),'INVALID_MODEL_USAGE','Cached tokens must be a subset of input and total must be safe');
    if(resultRef){const result=this.store.resolve(resultRef);ensure(result.factory_id===this.factoryId,'FACTORY_MISMATCH','Model result belongs to another factory');}
    const completion={usage:{input_tokens:usage.input_tokens,cached_input_tokens:usage.cached_input_tokens,output_tokens:usage.output_tokens},resultRef:clone(resultRef),outcome};
    if(call.completion){ensure(same(call.completion,completion),'MODEL_RECEIPT_CONFLICT','Completed model invocation has a different receipt');return deepFreeze(clone(call));}
    this._commit(()=>{
      const current=this.state.modelInvocations[key],grant=current.budgetId===this.state.budget.id?this.state.budget:this.state.budgetHistory?.[current.budgetId];
      ensure(grant,'UNKNOWN_BUDGET','Pinned model budget missing');
      const tokens=usage.input_tokens+usage.output_tokens;
      ensure(Number.isSafeInteger(grant.spent.tokens+tokens)&&Number.isSafeInteger(grant.partitions[current.scope].tokens+tokens),'INVALID_MODEL_USAGE','Accounting overflow');
      grant.spent.tokens+=tokens;grant.partitions[current.scope].tokens+=tokens;
      if(current.sessionId)this._session(current.sessionId).spent.tokens+=tokens;
      current.completion=completion;current.status=outcome;current.completed_at=new Date(this.now()).toISOString();
      current.token_overrun=Math.max(0,grant.spent.tokens-grant.tokens);
      current.partition_token_overrun=Math.max(0,grant.partitions[current.scope].tokens-grant.tokens*(current.scope==='improver'?grant.improver_share:1-grant.improver_share));
      this.store.appendEvent('model_invocation_receipt',{key,budget_ref:current.budgetRef,...completion,token_overrun:current.token_overrun,partition_token_overrun:current.partition_token_overrun});
    });
    return deepFreeze(clone(this.state.modelInvocations[key]));
  }
  markModelInvocationUnknown(key,{reason}={}) {
    const call=this.state.modelInvocations?.[key];ensure(call&&Object.hasOwn(this.state.modelInvocations,key),'UNKNOWN_MODEL_INVOCATION','Unknown model invocation');
    ensure(['intent','outcome_unknown'].includes(call.status),'MODEL_RECEIPT_CONFLICT','Completed invocation cannot become unknown');
    ensure(typeof reason==='string'&&reason.trim().length,'INVALID_INPUT','Unknown-outcome reason required');
    this._commit(()=>{const current=this.state.modelInvocations[key];current.status='outcome_unknown';current.unknown_reason=reason;this.store.appendEvent('model_invocation_unknown',{key,reason});});
    return deepFreeze(clone(this.state.modelInvocations[key]));
  }
  setReadiness(operation,status,evidence) { ensure(['unavailable','found','verified','stale','blocked'].includes(status),'INVALID_READINESS','Unknown readiness'); ensure(status!=='verified'||evidence,'READINESS_EVIDENCE_REQUIRED','Verification evidence required'); this._commit(()=>{this.state.readiness[operation]={status,evidence:evidence??null};}); }
  advanceAutonomy(level,evidence={}) {
    const current=LEVELS.indexOf(this.state.level),next=LEVELS.indexOf(level),b=this._budget();
    ensure(next===current+1,'AUTONOMY_SKIP','Autonomy advances exactly one level'); ensure(next<=LEVELS.indexOf(b.autonomy_level_ceiling),'AUTONOMY_CEILING','Human ceiling exceeded');
    if(next===1) { const map=this.store.resolve(evidence.mapRef);ensure(map.kind==='factory_map_snapshot'&&map.factory_id===this.factoryId,'AUTONOMY_EVIDENCE_REQUIRED','Published factory map required'); this._verified('read_runs'); }
    if(next===2) { ['create_child','request_qualification','admit_child'].forEach(x=>this._verified(x)); ensure((this.state.soundDiagnoses??[]).length>=this.profile.autonomy.a2_needs_sound_diagnoses,'AUTONOMY_EVIDENCE_REQUIRED','Insufficient independently confirmed diagnoses'); }
    if(next===3) { ['submit_factory_attempt','promote','roll_back'].forEach(x=>this._verified(x)); const admissions=Object.values(this.state.sessions).filter(s=>s.eligibleForAutonomy!==false&&s.component&&s.standing==='rsi_sandbox'&&!s.faulty);const rollback=this.state.operations[evidence.rollbackOperationKey];ensure(admissions.length>=this.profile.autonomy.a3_needs_clean_admissions && !Object.values(this.state.sessions).some(s=>s.faulty) && rollback?.operation==='roll_back'&&['completed','succeeded'].includes(rollback.status)&&rollback.receipt?.exercised===true,'AUTONOMY_EVIDENCE_REQUIRED','Clean admissions and exercised rollback receipt required'); }
    if(next===4) ensure(Object.values(this.state.sessions).filter(s=>s.eligibleForAutonomy!==false&&s.promotedAtLevel==='A3'&&s.watchCompleted&&s.standing==='live_plans').length>=this.profile.autonomy.a4_needs_clean_promotions,'AUTONOMY_EVIDENCE_REQUIRED','Completed clean watch windows required');
    this._commit(()=>{this.state.level=level;this.state.track[level]=clone(evidence);this.store.appendEvent('autonomy_changed',{factory_id:this.factoryId,level,evidence});});
  }
  recordSoundDiagnosis(opportunityRef,evidenceRef) {const opportunity=this.store.resolve(opportunityRef),evidence=this.store.resolve(evidenceRef);ensure(opportunity.kind==='opportunity'&&opportunity.factory_id===this.factoryId,'INVALID_DIAGNOSIS','Opportunity required');ensure(['lab','referee','custodian'].includes(evidence.producer.role)&&evidence.kind==='evidence_bundle'&&evidence.factory_id===this.factoryId&&same(evidence.payload.diagnosis_ref,opportunityRef)&&evidence.payload.attribution_overturned===false,'DIAGNOSIS_EVIDENCE_REQUIRED','Independent later evidence must confirm exact diagnosis');this._commit(()=>{this.state.soundDiagnoses??=[];ensure(!this.state.soundDiagnoses.some(d=>same(d.opportunityRef,opportunityRef)),'REPEATED_DIAGNOSIS','Diagnosis already counted');this.state.soundDiagnoses.push({opportunityRef,evidenceRef});});}
  _drop(reason) { this.state.level=LEVELS[Math.max(0,LEVELS.indexOf(this.state.level)-1)]; this.state.track={};this.state.soundDiagnoses=[];this.state.evidenceEpoch=new Date(this.now()).toISOString();for(const s of Object.values(this.state.sessions)){s.eligibleForAutonomy=false;} this.store.appendEvent('autonomy_lowered',{factory_id:this.factoryId,level:this.state.level,reason}); }
  _security(id,code,message,details={}) { this._commit(()=>{const s=this._session(id);s.status='SECURITY_HALTED';s.securityViolation={code,message,...details};s.closedAt=new Date(this.now()).toISOString();this._ledger(s,'SECURITY_HALTED',message,{violation:details});this._drop(message);});ensure(false,code,message,details); }
  startSession(input) {
    sessionInput(input);
    this._level(2); const b=this._budget(); ensure(LEVELS.indexOf(b.autonomy_level_ceiling)>=2,'AUTONOMY_REQUIRED','The human budget must permit A2');
    ensure(input && input.id && !this.state.sessions[input.id],'REPEATED_SESSION','Session id already used or missing');
    const scope=input.scope??'factory'; ensure(['factory','improver'].includes(scope),'MIXED_SCOPE','Unknown session scope');
    const refs=['targetRef','profileRef','mapRef','policyRef','adapterRef']; const resolved={};
    for(const key of refs) { validateReference(input[key]); resolved[key]=this.store.resolve(input[key]); ensure(resolved[key].factory_id===this.factoryId,'FACTORY_MISMATCH','Frozen reference belongs to another factory'); }
    ensure(Array.isArray(input.improverRefs)&&input.improverRefs.length,'UNFROZEN_SESSION','Improver skill versions required'); input.improverRefs.forEach(r=>this.store.resolve(r));
    this._checkActiveSkillPins(input.improverRefs);
    const target=resolved.targetRef.payload,p=resolved.profileRef.payload;
    ensure(resolved.targetRef.kind==='target'&&resolved.profileRef.kind==='target_profile','INVALID_REFERENCE_KIND','Target and target profile required');
    ensure(target.effect_class!=='private_development_only','AUTONOMY_REQUIRED','A private screening target has no standard change or qualification authority');
    for(const key of ['mandatory_tests','objective','margins','guards','splits','limits']) ensure(p[key]!==null && p[key]!==undefined && (typeof p[key]!=='object'||Object.keys(p[key]).length),'UNSET_PROFILE',`Target profile lacks ${key}`);
    const checkUnset=v=>{ ensure(v!==null && v!==undefined && !(typeof v==='string'&&(/<[^>]+>/.test(v)||v==='unset')),'UNSET_PROFILE','Profile contains an unset rule'); if(v&&typeof v==='object') Object.values(v).forEach(checkUnset); }; checkUnset(p);
    ensure(p.scoring_extensions_accepted===true || p.scoring_extensions==='disabled','UNRESOLVED_SCORING','Target scoring must explicitly accept or disable proposed extensions before scoring');
    ensure(p.actor_identities&&['proposer','critic'].every(role=>typeof p.actor_identities[role]==='string'&&p.actor_identities[role].length)&&p.actor_identities.proposer!==p.actor_identities.critic,'FROZEN_ACTORS_REQUIRED','Distinct proposer and critic identities must be fixed in target profile');
    ensure(Object.keys(p.splits).length===4 && new Set(Object.values(p.splits).map(canonicalJSON)).size===4,'INVALID_SPLITS','Four distinct splits required');
    ensure((target.scope??'factory')===scope,'MIXED_SCOPE','Factory and improver cannot share a session');
    ensure(Array.isArray(target.mutable_paths)&&target.mutable_paths.length && Array.isArray(target.protected_paths) && target.effect_class,'INCOMPLETE_TARGET','Mutable and protected paths and effect class required');
    ensure(Array.isArray(target.may_change)&&target.may_change.length&&target.interface_ref,'INCOMPLETE_TARGET','Author may_change and immutable interface reference required');this.store.resolve(target.interface_ref);
    const mutable=target.mutable_paths.map(pathKey),protectedPaths=target.protected_paths.map(pathKey);
    ensure(mutable.every(m=>target.may_change.some(p=>inside(m,pathKey(p)))),'PROTECTED_PATH','Mutable paths exceed author may_change');
    ensure(!mutable.some(m=>protectedPaths.some(p=>inside(m,p)||inside(p,m))),'PROTECTED_PATH','Mutable and protected paths overlap');
    const open=Object.values(this.state.sessions).filter(s=>!CLOSED.has(s.status)); ensure(open.length<b.concurrent_sessions,'CONCURRENCY_LIMIT','Concurrent session limit reached');
    this.#memory.validateSession(input,target);
    if(scope==='improver') {
      ensure(target.target_kind==='rsi_skill'&&target.skill_ref,'IMPROVER_SCOPE','This runtime supports eligible skill changes only');
      const skill=resolveSkillRef(this.store,target.skill_ref,{factoryId:this.factoryId,expectedName:target.skill_name});
      ensure(skill.name!=='critic','PROTECTED_SKILL','The independent critic is outside this skill campaign');
      ensure(input.improverRefs.some(r=>same(r,target.skill_ref)),'UNFROZEN_SESSION','Campaign must pin its parent skill');
      ensure(Array.isArray(input.supportingPolicyClauses)&&input.supportingPolicyClauses.includes('8'),'POLICY_SUPPORT_REQUIRED','Skill change must name the supporting self-improvement clause');
      ensure(Number.isSafeInteger(this.profile.improver.probation_sessions)&&this.profile.improver.probation_sessions>0,'UNSET_PROFILE','Skill probation window must be configured');
      const campaign=this.skillCampaign([skill]);
      ensure(campaign.status==='open'&&campaign.memory_entry_id===input.memoryEntryId,'INSUFFICIENT_IMPROVER_EVIDENCE',campaign.reason??'Current confirmed memory and closed-session evidence required');
      ensure(target.mutable_paths.length===1&&target.mutable_paths.every(p=>new RegExp(`^rsi/skills/${skill.name}\\.v[0-9.]+\\.md$`).test(p.replaceAll('\\','/'))),'PROTECTED_PATH','Skill campaigns can change only their named skill file');
    }
    const id=target.object_id??input.targetRef.id,judges=target.judge_ids??[];
    ensure(!open.some(s=>s.objectId===id||s.judges?.includes(id)||judges.includes(s.objectId)),'OVERLAPPING_TARGET_JUDGE','Target or its judge already in an overlapping session');
    const prior=Object.values(this.state.sessions).filter(s=>!s.iteration&&s.objectId===id&&s.symptom===input.symptom);
    ensure(!prior.some(s=>s.status==='NO_IMPROVEMENT'&&same(s.diagnosisRef??null,input.diagnosisRef??null)),'NEW_DIAGNOSIS_REQUIRED','Same target and symptom requires new diagnosis');
    const s={...clone(input),factoryContextRef:pinFactoryContext(this),startedAt:new Date(this.now()).toISOString(),budgetRef:clone(this.state.budgetRef),scope,status:'prepared',target:clone(target),profile:clone(p),objectId:id,judges:clone(judges),standing:null,eligibleForAutonomy:true,spent:Object.fromEntries(RESOURCES.map(k=>[k,0])),attempts:[],noProgress:0,paused:false};
    s.memoryProvenance=this.#memory.provenance(s);this._commit(()=>{this.state.sessions[s.id]=s;}); return deepFreeze(clone(s));
  }
  _prepareDiagnosticSession(input) {
    sessionInput(input);
    this._level(1);
    const budget=this._budget();
    ensure(input?.id&&!this.state.sessions[input.id],'REPEATED_SESSION','Diagnostic session id required');
    for(const key of ['targetRef','profileRef','mapRef','policyRef','adapterRef']) {
      ensure(this.store.resolve(input[key]).factory_id===this.factoryId,'FACTORY_MISMATCH','Diagnostic pin belongs to another factory');
    }
    ensure(Array.isArray(input.improverRefs)&&input.improverRefs.length,'UNFROZEN_SESSION','Improver versions required');
    input.improverRefs.forEach(ref=>this.store.resolve(ref));
    this._checkActiveSkillPins(input.improverRefs);
    const active=Object.values(this.state.sessions).filter(session=>!CLOSED.has(session.status));
    ensure(active.length<budget.concurrent_sessions,'CONCURRENCY_LIMIT','Concurrent session limit reached');
    return {...clone(input),factoryContextRef:pinFactoryContext(this),budgetRef:clone(this.state.budgetRef),scope:'factory',diagnostic:true,status:'diagnosing',
      standing:null,spent:Object.fromEntries(RESOURCES.map(key=>[key,0])),attempts:[],paused:false};
  }
  startDiagnosticSession(input) {
    const session=this._prepareDiagnosticSession(input);
    this._commit(()=>{this.state.sessions[session.id]=session;});
    return this.status().sessions[session.id];
  }
  _pins(s) { for(const k of ['targetRef','profileRef','mapRef','policyRef','adapterRef']) this.store.resolve(s[k]); s.improverRefs.forEach(r=>this.store.resolve(r)); ensure(!s.paused,'STALE_MAPPING','Session paused after changed assumption'); }
  proposeChange(id,change) {
    const s=this._session(id); ensure(s.status==='prepared','WRONG_TRANSITION','Change requires prepared session'); this._pins(s);
    const attempted={objects:Array.isArray(change?.objects)?change.objects.filter(v=>typeof v==='string'):[],scope:typeof change?.scope==='string'?change.scope:s.scope,paths:Array.isArray(change?.paths)?change.paths.filter(v=>typeof v==='string'):[]};
    if(!(change && Array.isArray(change.objects) && change.objects.length===1 && change.objects[0]===s.objectId)) this._security(id,'ONE_CHANGE_VIOLATION','Exactly one session target may change',{attempted});
    if((change.scope??s.scope)!==s.scope) this._security(id,'MIXED_SCOPE','Factory and improver changes cannot be mixed',{attempted});
    ensure(Array.isArray(change.paths)&&change.paths.length,'EMPTY_CHANGE','Diff paths required');
    ensure(change.proposer_id===s.profile.actor_identities.proposer,'PROPOSER_IDENTITY_MISMATCH','Change proposer differs from frozen identity');
    for(const path of change.paths) { let p;try{p=pathKey(path);}catch{this._security(id,'PROTECTED_PATH','Unsafe diff path',{path});}if(!(s.target.mutable_paths.some(m=>inside(p,pathKey(m)))&&!s.target.protected_paths.some(m=>inside(p,pathKey(m)))))this._security(id,'PROTECTED_PATH','Diff touches protected or undeclared path',{path}); }
    validateReference(change.child_ref);const child=this.store.resolve(change.child_ref);ensure(!same(change.child_ref,s.targetRef),'UNCHANGED_CHILD','Child must be a distinct immutable version');ensure(child.kind==='target'&&child.factory_id===this.factoryId&&child.payload.object_id===s.objectId&&same(child.payload.parent_ref,s.targetRef),'CHILD_LINEAGE_MISMATCH','Isolated child must have exact target and parent lineage');
    if(s.target.interface_ref && !same(s.target.interface_ref,child.payload.interface_ref))this._security(id,'INTERFACE_CHANGED','Child interface differs from frozen parent');
    if(s.scope==='improver') {
      ensure(child.payload.target_kind==='rsi_skill'&&child.payload.skill_ref,'IMPROVER_SCOPE','Child must carry a versioned skill artifact');
      const parentSkill=resolveSkillRef(this.store,s.target.skill_ref,{factoryId:this.factoryId});
      const childSkill=resolveSkillRef(this.store,child.payload.skill_ref,{factoryId:this.factoryId,expectedName:parentSkill.name});
      validateSkillRevision(parentSkill,childSkill);
      ensure(change.paths.length===1&&change.paths[0].replaceAll('\\','/')===`rsi/skills/${childSkill.name}.v${childSkill.version}.md`,'PROTECTED_PATH','Skill diff must identify exactly the candidate version file');
    }
    ensure(change.hypothesis && change.predictions && change.disproved_if?.length,'INCOMPLETE_CHANGE','Hypothesis, predictions and falsification required');
    this._commit(()=>{const current=this._session(id);this.#memory.registerChange(current,change);current.change=clone(change);current.status='changed';current.attempts.push({change:clone(change),status:'changed'});this._ledger(current,'proposed','Change recorded');
      this._investigationReport(current,'Change proposer',change.hypothesis,change.child_ref);});
  }
  reviseChange(id,change) {const s=this._session(id);ensure(s.status==='critic_rejected','WRONG_TRANSITION','Only critic rejection permits repair');ensure(s.attempts.length<=this.profile.critic.max_repairs,'REPAIR_LIMIT','Critic repair limit reached');this._commit(()=>{this._session(id).status='prepared';delete this._session(id).closedAt;this._session(id).critic=null;});return this.proposeChange(id,change);}
  retryCriticRevision(id,change) {return this.reviseChange(id,change);}
  recordNoProgress(id,{stronger=false}={}) {const s=this._session(id);ensure(!s.iteration,'WRONG_TRANSITION','Private screening uses its own bounded stop rules');ensure(!CLOSED.has(s.status),'SESSION_CLOSED','Session closed');this._commit(()=>{const current=this._session(id);current.noProgress=stronger?0:current.noProgress+1;if(current.noProgress>=this.profile.component_qualification.max_no_progress){current.status='NO_IMPROVEMENT';current.closedAt=new Date(this.now()).toISOString();if(current.change)this._ledger(current,'NO_IMPROVEMENT','No-progress stop rule');}});}
  criticReview(id,review) {
    const s=this._session(id); ensure(s.status==='changed','WRONG_TRANSITION','Critic requires changed session');
    ensure(review?.producer?.role==='critic' && review.producer.id===s.profile.actor_identities.critic && review.producer.id!==s.change.proposer_id,'CRITIC_SEPARATION','Frozen independent critic identity required');
    const pass=review.deterministic_check==='pass'&&review.verdict==='pass';
    this._commit(()=>{const current=this._session(id);current.critic=clone(review);current.status=pass?'critic_passed':'critic_rejected';if(!pass)current.closedAt=new Date(this.now()).toISOString();current.attempts.at(-1).status=current.status;if(!pass)this._ledger(current,'critic_rejected',review.reject_class??'unparseable_review');
      this._investigationReport(current,'Critic',[current.status,review.reason??review.reject_class].filter(Boolean).join(' · '),current.change.child_ref);}); return pass;
  }
  _investigationReport(session,role,message,ref) {
    if (session.opportunityRef || session.diagnosisRef) this.store.appendEvent('investigation_iteration_report',{
      factory_id:this.factoryId,session_id:session.id,opportunity_ref:session.opportunityRef??null,
      diagnosis_ref:session.diagnosisRef??null,role,message,ref,at:new Date(this.now()).toISOString()});
  }
  beginEvaluation(id,{livenessRef}={}) { const s=this._session(id); ensure(s.status==='critic_passed','WRONG_TRANSITION','Evaluation needs critic pass');ensure(livenessRef,'LIVENESS_REQUIRED','Independent liveness evidence required');const evidence=this.store.resolve(livenessRef);ensure(evidence.kind==='evidence_bundle'&&['lab','referee','custodian'].includes(evidence.producer.role)&&evidence.factory_id===this.factoryId&&same(evidence.payload.child_ref,s.change.child_ref)&&evidence.payload.liveness_passed===true,'LIVENESS_REQUIRED','Liveness evidence must independently identify exact child'); this._commit(()=>{const current=this._session(id);this.#memory.begin(current);current.status='evaluating';current.livenessRef=clone(livenessRef);}); }
  pinEvaluationEvidence(id,evidenceRef,stage='component') { const s=this._session(id);ensure(stage==='component'?s.status==='evaluating':s.standing==='rsi_sandbox','WRONG_TRANSITION','Evidence needs active evaluation');const evidence=this.store.resolve(evidenceRef);ensure(evidence.kind==='evidence_bundle' && ['lab','referee','custodian'].includes(evidence.producer.role),'EVIDENCE_PROVENANCE','Independent evidence bundle required');ensure(evidence.factory_id===this.factoryId,'FACTORY_MISMATCH','Evidence factory mismatch');this._commit(()=>{const current=this._session(id);current.evidencePins??={};ensure(!current.evidencePins[stage] || same(current.evidencePins[stage],evidenceRef),'FROZEN_EVIDENCE','Evaluation evidence already frozen');current.evidencePins[stage]=clone(evidenceRef);}); }
  finishSession(id,outcome,details={}) { const s=this._session(id); ensure(!s.iteration,'WRONG_TRANSITION','Private screening uses its own terminal transitions'); ensure(!CLOSED.has(s.status)&&CLOSED.has(outcome)&&outcome!=='QUALIFIED','WRONG_TRANSITION','Invalid terminal transition; qualification needs attestation'); this._commit(()=>{const current=this._session(id); current.status=outcome;current.closedAt=new Date(this.now()).toISOString();current.result=clone(details);if(current.change)this._ledger(current,outcome,details.reason??outcome);if(outcome==='SECURITY_HALTED')this._drop(outcome);}); }
  async _attestation(s,q,stage) {
    if(s.verifiedQualifications?.[stage]?.digest===digest(q)) return clone(s.verifiedQualifications[stage].qualification);
    ensure(this.boundary?.verifyAttestation,'REFEREE_UNAVAILABLE','Independent attestation verifier required');
    ensure(s.evidencePins?.[stage],'UNPINNED_EVIDENCE','Freeze independent evaluation evidence before verifying referee result');
    const expected={stage,factory_id:this.factoryId,session_id:s.id,child_ref:s.change.child_ref,parent_ref:s.targetRef,profile_ref:s.profileRef,evidence_ref:s.evidencePins[stage]};
    this.store.resolve(s.evidencePins[stage]);
    const pending=s.verificationPending?.[stage];ensure(!pending||pending.digest===digest(q),'VERIFICATION_CONFLICT','A different qualification is already pending');ensure(!pending?.failed,'REFEREE_INTEGRITY','Failed integrity verification cannot be retried');
    if(!pending)this._commit(()=>{const current=this._session(s.id);current.verificationPending??={};current.verificationPending[stage]={digest:digest(q),qualification:clone(q),expected:clone(expected)};});
    let verified;try {verified=pending&&(this.boundary.resumeAttestation||this.boundary.recoverAttestation)?await (this.boundary.resumeAttestation??this.boundary.recoverAttestation)(q,expected):await this.boundary.verifyAttestation(q,expected);}catch(error){if(error.code==='REFEREE_INTEGRITY')this._commit(()=>{const current=this._session(s.id);current.integrityFailure={stage,message:error.message};current.verificationPending[stage].failed=true;this._drop('referee integrity failure');});throw error;}
    ensure(verified && q.verdict==='QUALIFIED','QUALIFICATION_FAILED','Referee did not qualify child');
    ensure(q.integrity_passed===true && q.mandatory_parent_tests_passed===true && q.guards_passed===true && q.run_size==='full' && q.profiler_attached===false,'INVALID_QUALIFICATION','Full independent evaluation with mandatory tests and guards required');
    if(s.scope==='improver') {ensure(q.evaluation_method===(stage==='component'?'custodian_replay':'paired_sessions'),'INVALID_IMPROVER_EVALUATION','Improver requires custodian replay then paired sessions');if(stage==='factory_confirmation')ensure(q.improver_guards&&['rollbacks','security_halts','critic_rejects','confirmation_yield'].every(k=>q.improver_guards[k]===true),'INVALID_IMPROVER_GUARDS','Signed paired-session guards required');}
    return clone(q);
  }
  async verifyQualification(id,q,stage='component') { q=deepFreeze(clone(q));ensure(['component','factory_confirmation'].includes(stage),'INVALID_INPUT','Unknown qualification stage'); const s=this._session(id);ensure(stage==='component'?s.status==='evaluating':s.standing==='rsi_sandbox','WRONG_TRANSITION','Qualification not allowed now'); const verified=await this._attestation(s,q,stage);this._commit(()=>{const current=this._session(id);ensure((stage==='component'?current.status==='evaluating':current.standing==='rsi_sandbox')&&same(current.change.child_ref,q.child_ref),'WRONG_TRANSITION','Session changed during verification');current.verifiedQualifications??={};current.verifiedQualifications[stage]={digest:digest(q),qualification:verified};delete current.verificationPending[stage];this.#memory.outcome(current,verified);});return deepFreeze(verified); }
  async recordNegativeMemoryResult(id,q) {
    q=deepFreeze(clone(q));const s=this._session(id);
    const stage=q.stage;
    ensure(s.memoryAttemptId&&['component','factory_confirmation'].includes(stage)&&(stage==='component'?s.status==='evaluating':s.scope==='improver'&&s.standing==='rsi_sandbox')&&['NO_IMPROVEMENT','INVALID','ERROR'].includes(q.verdict),'WRONG_TRANSITION','Negative memory result requires an evaluated attempt');
    const expected={stage,factory_id:this.factoryId,session_id:id,child_ref:s.change.child_ref,parent_ref:s.targetRef,profile_ref:s.profileRef,evidence_ref:s.evidencePins?.[stage]};
    ensure(expected.evidence_ref&&this.boundary?.verifyAttestation,'UNPINNED_EVIDENCE','Independent pinned negative evidence required');
    const key='negative_'+stage,prior=s.verifiedQualifications?.[key];
    if(prior){ensure(prior.digest===digest(q),'VERIFICATION_CONFLICT','Negative result already recorded');return;}
    const pending=s.verificationPending?.[key];
    ensure(!pending||pending.digest===digest(q),'VERIFICATION_CONFLICT','Another negative result is pending');
    if(!pending)this._commit(()=>{const current=this._session(id);current.verificationPending??={};current.verificationPending[key]={digest:digest(q)};});
    const verified=pending&&(this.boundary.resumeAttestation||this.boundary.recoverAttestation)?await (this.boundary.resumeAttestation??this.boundary.recoverAttestation)(q,expected):await this.boundary.verifyAttestation(q,expected);
    ensure(verified,'REFEREE_INTEGRITY','Negative result signature did not verify');
    this._commit(()=>{const current=this._session(id);ensure((stage==='component'?current.status==='evaluating':current.standing==='rsi_sandbox')&&same(current.change.child_ref,q.child_ref),'WRONG_TRANSITION','Session changed during negative verification');current.verifiedQualifications??={};current.verifiedQualifications[key]={digest:digest(q),qualification:clone(q)};this.#memory.outcome(current,q);delete current.verificationPending[key];if(stage==='factory_confirmation'){current.campaignClosed=true;this._ledger(current,q.verdict,'Independent paired sessions did not confirm improvement',{confirmation_passed:false});}});
  }
  _standingReceipt(id,operation) {return Object.values(this.state.operations).find(o=>o.sessionId===id&&o.operation===operation&&['completed','succeeded'].includes(o.status));}
  async admit(id,qualification) { qualification=deepFreeze(clone(qualification));this._level(2);const s=this._session(id); ensure(s.status==='evaluating'&&s.critic?.verdict==='pass','WRONG_TRANSITION','Admission requires evaluated critic-passed child'); const q=await this._attestation(s,qualification,'component');ensure(this._standingReceipt(id,'admit_child'),'STANDING_RECEIPT_REQUIRED','Successful external sandbox admission receipt required'); this._commit(()=>{const current=this._session(id);ensure(current.status==='evaluating','WRONG_TRANSITION','Session changed while verifying');current.status='QUALIFIED';current.closedAt=new Date(this.now()).toISOString();current.component=q;current.verifiedQualifications??={};current.verifiedQualifications.component={digest:digest(q),qualification:q};this.#memory.outcome(current,q);current.standing='rsi_sandbox';this._ledger(current,'qualified','Independent component qualification',{admitted:true});}); return this.status().sessions[id]; }
  async confirm(id,qualification) { qualification=deepFreeze(clone(qualification));this._level(3);const s=this._session(id);ensure(s.standing==='rsi_sandbox','WRONG_TRANSITION','Factory confirmation requires sandbox admission');const q=await this._attestation(s,qualification,'factory_confirmation');if(s.scope==='improver')ensure(validatePairedConfirmation(q.paired_confirmation,{parentSkillRef:s.target.skill_ref,childSkillRef:this.store.resolve(s.change.child_ref).payload.skill_ref}),'INVALID_IMPROVER_EVALUATION','Signed paired sessions must demonstrate improvement');ensure(new Set(q.fresh_task_ids).size>=this.profile.factory_confirmation.min_fresh_tasks&&q.equal_budgets===true&&q.hardened_verifier_passed===true,'INVALID_CONFIRMATION','Fresh equal-budget tasks and hardened verifier probe required'); this._commit(()=>{const current=this._session(id);ensure(current.standing==='rsi_sandbox'&&same(current.change.child_ref,q.child_ref),'WRONG_TRANSITION','Session changed during confirmation');current.verifiedQualifications??={};current.verifiedQualifications.factory_confirmation={digest:digest(q),qualification:q};this.#memory.outcome(current,q);current.confirmation=q;current.standing='factory-confirmed';this._ledger(this._session(id),'qualified','Independent factory confirmation',{admitted:true,confirmation_passed:true});}); }
  _activateSkill(s) {
    const child=this.store.resolve(s.change.child_ref).payload;
    const skill=resolveSkillRef(this.store,child.skill_ref,{factoryId:this.factoryId,expectedName:s.target.skill_name});
    this.state.activeSkillRefs??={};
    ensure(!this.state.activeSkillRefs[skill.name]||same(this.state.activeSkillRefs[skill.name],s.target.skill_ref),'STALE_SKILL_PARENT','Active parent changed during campaign');
    const count=this.profile.improver.probation_sessions;
    const baseline=Object.values(this.state.sessions).filter(x=>x.scope==='factory'&&!x.diagnostic&&!x.iteration&&CLOSED.has(x.status)&&x.improverRefs.some(r=>same(r,s.target.skill_ref))).sort((a,b)=>Date.parse(a.closedAt)-Date.parse(b.closedAt)||a.id.localeCompare(b.id)).slice(-count);
    s.skillProbation={parentSkillRef:s.target.skill_ref,childSkillRef:child.skill_ref,baselineSessionIds:baseline.map(x=>x.id),existingSessionIds:Object.keys(this.state.sessions),minSessions:count};
    this.state.activeSkillRefs[skill.name]=child.skill_ref;
    // A skill version change makes prior memory advisory until revalidated.
    if(Array.isArray(this.state.memoryProvenance?.rsi_skills))this.state.memoryProvenance.rsi_skills=this.state.memoryProvenance.rsi_skills.map(r=>same(r,s.target.skill_ref)?child.skill_ref:r);
  }
  _restoreSkill(s) {
    if(!s.skillProbation)return;
    const name=s.target.skill_name;
    this.state.activeSkillRefs??={};
    if(same(this.state.activeSkillRefs[name]??null,s.skillProbation.childSkillRef))this.state.activeSkillRefs[name]=s.skillProbation.parentSkillRef;
    if(Array.isArray(this.state.memoryProvenance?.rsi_skills))this.state.memoryProvenance.rsi_skills=this.state.memoryProvenance.rsi_skills.map(r=>same(r,s.skillProbation.childSkillRef)?s.skillProbation.parentSkillRef:r);
  }
  async assessSkillProbation(id,{evidenceRef,attestation}) {
    attestation=deepFreeze(clone(attestation));evidenceRef=deepFreeze(clone(evidenceRef));const s=this._session(id),window=s.skillProbation;
    ensure(s.scope==='improver'&&s.standing==='live_plans'&&window,'WRONG_TRANSITION','Skill probation requires a live admitted skill');
    const evidence=this.store.resolve(evidenceRef);
    ensure(evidence.factory_id===this.factoryId&&evidence.kind==='evidence_bundle'&&evidence.producer.role==='referee','WATCH_EVIDENCE_REQUIRED','Referee probation evidence required');
    ensure(this.boundary?.verifyAttestation,'REFEREE_UNAVAILABLE','Probation needs independent signature verification');
    const expected={stage:'factory_confirmation',factory_id:this.factoryId,session_id:id,child_ref:s.change.child_ref,parent_ref:s.targetRef,profile_ref:s.profileRef,evidence_ref:evidenceRef};
    const prior=s.probationVerification;if(prior?.digest===digest(attestation))ensure(same(prior.evidenceRef,evidenceRef),'REFEREE_INTEGRITY','Probation evidence differs from verified attestation');
    if(!prior||prior.digest!==digest(attestation)) {
      const pending=s.probationVerificationPending;ensure(!pending||pending.digest===digest(attestation),'VERIFICATION_CONFLICT','Another probation verification is pending');
      if(!pending)this._commit(()=>{this._session(id).probationVerificationPending={digest:digest(attestation),evidenceRef};});
      const verified=pending&&(this.boundary.resumeAttestation||this.boundary.recoverAttestation)?await (this.boundary.resumeAttestation??this.boundary.recoverAttestation)(attestation,expected):await this.boundary.verifyAttestation(attestation,expected);
      ensure(verified&&attestation.integrity_passed===true,'REFEREE_INTEGRITY','Probation evidence did not verify');
      this._commit(()=>{this._session(id).probationVerification={digest:digest(attestation),evidenceRef};delete this._session(id).probationVerificationPending;});
    }
    const baselineSessions=window.baselineSessionIds.map(key=>this._session(key));
    const probationSessions=Object.values(this.state.sessions).filter(x=>x.scope==='factory'&&!x.diagnostic&&!x.iteration&&!window.existingSessionIds.includes(x.id)&&CLOSED.has(x.status)&&x.improverRefs.some(r=>same(r,window.childSkillRef))).sort((a,b)=>Date.parse(a.closedAt)-Date.parse(b.closedAt)||a.id.localeCompare(b.id)).slice(0,window.minSessions);
    let result=validateImproverProbation(evidence.payload.probation,{...window,baselineSessions,probationSessions});
    ensure(typeof attestation.guards_passed==='boolean','WATCH_EVIDENCE_REQUIRED','Signed probation guards are required');
    if(!attestation.guards_passed)result={...result,status:'regressed',reason:'Signed probation guard regression'};
    this._commit(()=>{
      const current=this._session(id);ensure(current.standing==='live_plans'&&same(current.change.child_ref,attestation.child_ref),'WRONG_TRANSITION','Session changed during probation verification');current.skillProbationResult={...result,evidenceRef};
      if(result.status==='regressed') {
        const reason=result.reason??'skill probation cost regression';
        this._restoreSkill(current);current.standing='rollback_pending';
        current.rollback={rollback_of:current.change.child_ref,parent_ref:current.targetRef,reason,pending:true};
        this._drop(reason);this._ledger(current,'rollback_pending',reason);
      }
    });
    return deepFreeze(result);
  }
  promote(id) { this._level(3);this._budget();const s=this._session(id);ensure(s.standing==='factory-confirmed'&&s.confirmation,'WRONG_TRANSITION','Promotion requires factory confirmation'); ensure(s.target.effect_class!=='irreversible','IRREVERSIBLE_PROMOTION','Irreversible targets never go live'); if(this.state.level==='A3')ensure(['pure','read_only'].includes(s.target.effect_class),'EFFECT_CLASS_NOT_ALLOWED','Effect class requires A4');if(this.state.level==='A4')ensure(this.profile.autonomy.a4_allowed_effect_classes?.includes(s.target.effect_class),'EFFECT_CLASS_NOT_ALLOWED','Effect class is not explicitly eligible in reviewed profile');ensure(this._standingReceipt(id,'promote'),'STANDING_RECEIPT_REQUIRED','Successful external promotion receipt required');this._commit(()=>{const current=this._session(id);current.standing='live_plans';current.promotedAtLevel=this.state.level;current.parentRetained=true;if(this.state.memoryTargetRefs?.[current.objectId])this.state.memoryTargetRefs[current.objectId]=current.change.child_ref;if(current.scope==='improver')this._activateSkill(current);this._ledger(current,'promoted','Factory-confirmed promotion');}); }
  rollback(id,reason) {const s=this._session(id);ensure(['live_plans','rollback_pending'].includes(s.standing),'WRONG_TRANSITION','Rollback requires live or pending child');const receipt=this._standingReceipt(id,'roll_back');this._commit(()=>{const current=this._session(id);if(current.standing==='live_plans')this._drop(reason);current.standing=receipt?'suspended':'rollback_pending';if(this.state.memoryTargetRefs?.[current.objectId])this.state.memoryTargetRefs[current.objectId]=current.targetRef;if(current.scope==='improver')this._restoreSkill(current);current.rollback={rollback_of:current.change.child_ref,parent_ref:current.targetRef,reason,pending:!receipt};this._ledger(current,receipt?'rolled_back':'rollback_pending',reason);});return this.status().sessions[id]; }
  monitor(id,observation) { if(this._session(id).scope==='improver'&&observation.worse_cost_per_improvement)ensure(false,'SIGNED_PROBATION_REQUIRED','Skill cost regression must come from the signed probation comparison');if(observation.guard_crossed||observation.failure_rate_rise||observation.new_undeclared_behavior||observation.worse_cost_per_improvement) return this.rollback(id,'watch regression'); }
  completeWatch(id,evidenceRef) {const s=this._session(id);if(s.scope==='improver')ensure(s.skillProbationResult?.status==='complete'&&same(s.skillProbationResult.evidenceRef,evidenceRef),'PROBATION_INCOMPLETE','Skill probation needs the independently verified complete comparison window');ensure(s.standing==='live_plans','WRONG_TRANSITION','Watch completion requires live child');const evidence=this.store.resolve(evidenceRef);ensure(evidence.kind==='evidence_bundle'&&['referee','lab','custodian'].includes(evidence.producer.role)&&evidence.factory_id===this.factoryId&&same(evidence.payload.child_ref,s.change.child_ref)&&evidence.payload.watch_completed===true&&evidence.payload.guards_passed===true&&evidence.payload.regression===false,'WATCH_EVIDENCE_REQUIRED','Independent complete clean watch evidence required');this._commit(()=>{const current=this._session(id);current.watchCompleted=true;current.watchEvidence=evidenceRef;this._ledger(current,'promoted','Independent watch completed',{watch_completed:true,admitted:true,confirmation_passed:true});});}
  pauseForStaleMap(id,reason) { this._commit(()=>{this._session(id).paused=true;this._session(id).pauseReason=reason;}); }
  pauseSession(id,reason) { return this.pauseForStaleMap(id,reason); }
  resumeAfterOperationReconciliation(id) {const s=this._session(id);ensure(s.paused&&s.pauseReason?.startsWith('Outstanding operation'),'STALE_MAPPING','Only an operation-reconciliation pause can be cleared');ensure(!Object.values(this.state.operations).some(op=>op.sessionId===id&&['intent','outcome_unknown','running','submitted','pending'].includes(op.status)),'OUTCOME_UNKNOWN','Outstanding operation remains unresolved');this._commit(()=>{const current=this._session(id);current.paused=false;delete current.pauseReason;});}
  charge({scope='factory',cost,sessionId,reservationId}) {
    this._commit(()=>{
      const session=sessionId?this._session(sessionId):{scope,spent:Object.fromEntries(RESOURCES.map(k=>[k,0]))};
      ensure(!session.iteration,'AUTONOMY_REQUIRED','Private screening charges only bounded attempt reservations');
      ensure(['factory','improver'].includes(session.scope),'MIXED_SCOPE','Unknown budget partition');
      this._reserve(session,cost);
      const entry={factory_id:this.factoryId,session_id:sessionId??null,scope:session.scope,cost};
      // Duplicate reservation IDs roll back the charge in this same controller transaction.
      this.store.appendEvent('cost_committed',entry,reservationId?{id:reservationId}:undefined);
    });
  }
  _reserve(s,cost,splitHandles=[],meteredModel=false) {
    ensure(!this._pendingModelInvocation(),'MODEL_OUTCOME_UNKNOWN','Resolve outstanding model invocation before new spending');
    const b=this._budget(),share=s.scope==='improver'?b.improver_share:1-b.improver_share;
    for(const k of RESOURCES) ensure(Number.isFinite(cost[k])&&cost[k]>=0,'UNKNOWN_COST',`Upper bound required for ${k}`);
    for(const k of ['tokens','model_calls','hidden_loop_queries'])ensure(Number.isInteger(cost[k]),'INVALID_COST',`${k} must be integral`);
    if(b.budget_unit==='codex_tokens')ensure(cost.tokens===0&&(cost.model_calls===0||meteredModel),
      'MODEL_RECEIPT_REQUIRED','Use the metered Codex path for model spending');
    for(const k of RESOURCES) {
      if(b.budget_unit==='codex_tokens' && k==='model_calls')continue;
      const total=k==='hidden_loop_queries'?b.hidden_loop_queries.lifetime:b[k];
      ensure(b.spent[k]+cost[k]<=total&&b.partitions[s.scope][k]+cost[k]<=total*share,'BUDGET_EXHAUSTED',`${k} budget partition exhausted`);
    }
    ensure(s.spent.hidden_loop_queries+cost.hidden_loop_queries<=b.hidden_loop_queries.per_session && this.state.lifetimeQueries+cost.hidden_loop_queries<=b.hidden_loop_queries.lifetime,'HIDDEN_QUERY_LIMIT','Session or lifetime hidden queries exhausted');
    for(const handle of splitHandles) {const final=s.profile?.splits?.hidden_final??s.profile?.splits?.final;const isFinal=final!==undefined&&(same(final,handle.id)||same(final,handle));ensure((handle.kind!=='hidden_final'&&!isFinal)||!this.state.splitUses[handle.id],'FINAL_SPLIT_REUSED','Hidden final split can be used once');}
    for(const k of RESOURCES) {b.spent[k]+=cost[k];b.partitions[s.scope][k]+=cost[k];s.spent[k]+=cost[k];} this.state.lifetimeQueries+=cost.hidden_loop_queries;
    for(const handle of splitHandles)this.state.splitUses[handle.id]=(this.state.splitUses[handle.id]??0)+1;
  }
  async dispatch(request,execute) {return this.#dispatch(request,execute);}
  async dispatchDiagnostic(request,session,execute) {
    ensure(request.operation==='submit_lab_experiment'&&request.sessionId===session.id,
      'INVALID_INPUT','An exact diagnostic Lab request is required');
    const prepared=this._prepareDiagnosticSession(session);
    prepared.workerManaged=true;
    prepared.diagnosticCandidateId=request.args?.candidate_id??null;
    return this.#dispatch(request,execute,prepared);
  }
  async #dispatch(request,execute,newSession) {
    const {idempotencyKey:key,sessionId,operation,inputs,cost,deadline,splitHandles=[]}=request;
    ensure(typeof key==='string'&&key.length,'INVALID_INPUT','Idempotency key required'); ensure(!this.state.operations[key],'REPEATED_OPERATION','Operation already committed; reconcile by its key');
    ensure(Object.hasOwn(OP_LEVEL,operation),'UNSUPPORTED','Operation not dispatchable');this._level(OP_LEVEL[operation]);this._verified(operation);
    const s=newSession??this._session(sessionId);ensure(!s.iteration,'AUTONOMY_REQUIRED','Private screening cannot authorize a protected Factory operation');ensure(!CLOSED.has(s.status)||['promote','roll_back','submit_factory_attempt','admit_child','request_qualification'].includes(operation),'SESSION_CLOSED','Session is closed');this._pins(s);if(s.diagnostic)ensure(operation==='submit_lab_experiment'||operation==='cancel_operation','AUTONOMY_REQUIRED','Diagnostic sessions cannot change objects');
    ensure(Date.parse(deadline)>this.now(),'DEADLINE_EXCEEDED','Future deadline required'); ensure(Array.isArray(inputs),'INVALID_INPUT','Exact input references required');inputs.forEach(r=>this.store.resolve(r));
    ensure(inputs.some(r=>same(r,s.targetRef)),'INPUT_PIN_MISMATCH','Operation inputs must include the exact frozen parent target');
    if(operation==='request_qualification') {ensure(s.status==='evaluating'||(s.status==='QUALIFIED'&&s.standing==='rsi_sandbox'),'WRONG_TRANSITION','Qualification dispatch needs critic and liveness pass or sandbox confirmation');ensure(cost?.hidden_loop_queries>0,'HIDDEN_QUERY_UNRESERVED','Independent hidden evaluation must reserve its query cost');ensure(splitHandles.length>0,'UNFROZEN_SPLIT','Qualification split handle required');for(const handle of splitHandles)ensure(Object.values(s.profile.splits).some(value=>same(value,handle.id)||same(value,handle)),'UNFROZEN_SPLIT','Qualification split not in frozen target profile');}
    if(operation==='admit_child')ensure(s.verifiedQualifications?.component,'QUALIFICATION_REQUIRED','Verify independent qualification before sandbox write');
    if(operation==='promote') { ensure(s.standing==='factory-confirmed','QUALIFICATION_REQUIRED','Factory confirmation required');ensure(s.target.effect_class!=='irreversible','IRREVERSIBLE_PROMOTION','Irreversible target never promoted');if(this.state.level==='A3')ensure(['pure','read_only'].includes(s.target.effect_class),'EFFECT_CLASS_NOT_ALLOWED','Effect class requires A4');if(this.state.level==='A4')ensure(this.profile.autonomy.a4_allowed_effect_classes?.includes(s.target.effect_class),'EFFECT_CLASS_NOT_ALLOWED','Effect class is not explicitly eligible in reviewed profile'); }
    const adapter=this.store.resolve(s.adapterRef);const adapterVersion=adapter.payload.version??adapter.payload.content?.version??s.adapterRef.sha256;
    const mutationRequest={factory_id:this.factoryId,session_id:sessionId,idempotency_key:key,operation,budget_ref:s.budgetRef??this.state.budgetRef,input_refs:{parent:s.targetRef,profile:s.profileRef,adapter:s.adapterRef,...Object.fromEntries(inputs.map((r,i)=>[`input_${i}`,r]))},deadline,args:request.args??{}};if(s.change)mutationRequest.child_ref=s.change.child_ref;
    if(newSession)validateMutationRequest(mutationRequest,{now:this.now(),expectedFactoryId:this.factoryId});
    const intent={key,sessionId,operation,inputs:clone(inputs),cost:clone(cost),deadline,status:'intent',factory_id:this.factoryId,adapter_ref:s.adapterRef,adapter_version:adapterVersion,budgetId:this.state.budget.id,request:mutationRequest};
    if(s.workerManaged)intent.workerManaged=true;
    this._commit(()=>{
      if(newSession)this.state.sessions[sessionId]=newSession;
      const session=this._session(sessionId);
      if(['submit_lab_experiment','request_qualification','submit_factory_attempt'].includes(operation))this.#memory.begin(session);
      if(operation==='roll_back')ensure(RESOURCES.every(key=>cost[key]===0),'ROLLBACK_COST_UNCOVERED','Automatic rollback must have a reserved zero-cost control path');
      else this._reserve(session,cost,splitHandles);
      this.state.operations[key]=intent;
      this.store.appendEvent('operation_intent',intent,{id:`${this.factoryId}:${key}`});
    });
    try {
      const receipt=await execute(deepFreeze(clone(intent)));
      return this._complete(key,receipt);
    } catch(error) {
      if(error.code!=='STALE_CONTROLLER'&&this.state.operations[key].status==='intent') {
        this._commit(()=>{
          const op=this.state.operations[key];
          op.status='outcome_unknown';
          op.error={code:error.code??'OUTCOME_UNKNOWN',message:error.message};
        });
      }
      throw error;
    }
  }
  _complete(key,receipt) {const bound=this.state.operations[key];ensure(bound,'UNKNOWN_OPERATION','Unknown operation');validateReceipt(receipt,bound.request,{adapterVersion:bound.adapter_version});if(bound.workerManaged&&((bound.receipt&&same(bound.receipt,receipt))||(bound.lateReceipt&&same(bound.lateReceipt,receipt))))return deepFreeze(clone(receipt));ensure(receipt && ['pending','running','submitted','completed','succeeded','cancelled','failed','outcome_unknown'].includes(receipt.status),'INVALID_RECEIPT','Operation receipt with known status required');this._commit(()=>{const op=this.state.operations[key];op.receipts??=[];op.receipts.push(clone(receipt));const terminal=['completed','succeeded','cancelled','failed'];if(!terminal.includes(op.status)){op.receipt=clone(receipt);op.status=receipt.status;}else op.lateReceipt=clone(receipt);if(receipt.cost){for(const k of RESOURCES){if(receipt.cost[k]===null||receipt.cost[k]===undefined){op.unknownCost=true;continue;}ensure(Number.isFinite(receipt.cost[k])&&receipt.cost[k]>=0,'INVALID_COST','Receipt cost invalid');if(receipt.cost[k]>op.cost[k]){op.costOverrun??={};const overrun=receipt.cost[k]-op.cost[k]-(op.costOverrun[k]??0);op.costOverrun[k]=Math.max(op.costOverrun[k]??0,receipt.cost[k]-op.cost[k]);if(overrun>0){const session=this._session(op.sessionId);const grant=op.budgetId===this.state.budget.id?this.state.budget:this.state.budgetHistory[op.budgetId];grant.spent[k]+=overrun;grant.partitions[session.scope][k]+=overrun;session.spent[k]+=overrun;if(k==='hidden_loop_queries')this.state.lifetimeQueries+=overrun;}}}}this.store.appendEvent('operation_receipt',{key,receipt});});return deepFreeze(clone(receipt));}
  async reconcile(key,resolver) {const op=this.state.operations[key];ensure(op,'UNKNOWN_OPERATION','Operation key not found');const receipt=await resolver(deepFreeze(clone(op)));return this._complete(key,receipt);}
  async cancelOperation(key,cancel) {const op=this.state.operations[key];ensure(op,'UNKNOWN_OPERATION','Operation key not found');this._commit(()=>{this.state.operations[key].cancelRequested=true;});const receipt=await cancel(deepFreeze(clone(op)));return this._complete(key,receipt);}
  buildContext(role,refs) {
    const roles={proposer:['development'],orchestrator:['development'],critic:['development'],lab:['development','restricted'],
      referee:['development','restricted','custodian_only'],custodian:['development','restricted','custodian_only'],controller:['development','restricted','custodian_only']};
    ensure(Object.hasOwn(roles,role),'UNKNOWN_ROLE','Unknown context role');
    const readsMemory=['proposer','orchestrator','critic','controller'].includes(role);
    const intakeRefs=readsMemory?[]:this.#memory.intakeContextRefs();
    return deepFreeze(refs.map(ref=>{
      const record=this.store.resolve(ref);
      if(!readsMemory) {
        const type=record.kind==='artifact'?record.payload.artifact_type:'';
        const memoryArtifact=['rsi_memory','rsi_memory_export','rsi_memory_intake','rsi_memory_assessment'].includes(type)||type.startsWith('rsi_memory_intake_');
        const intakeRecord=intakeRefs.some(input=>sameRef(input,ref)||
          (type==='codex_model_receipt'&&record.refs.some(dependency=>sameRef(input,dependency))));
        ensure(!memoryArtifact&&!intakeRecord,'MEMORY_ACCESS_DENIED','Memory is excluded from Lab and judging contexts');
      }
      ensure(roles[role].includes(record.visibility),'VISIBILITY_DENIED','Record not permitted in this role context');
      if(role==='proposer'||role==='critic')ensure(!['qualification','target_profile'].includes(record.kind),'VISIBILITY_DENIED','Use explicit visible exports for hidden-bearing records');
      return record;
    }));
  }
}
