import path from 'node:path';
import {mkdir} from 'node:fs/promises';
import {setTimeout as sleep} from 'node:timers/promises';
import {artifact} from './assess.js';
import {listReproductions} from './reproduction.js';
import {approveIterationPlan, openIterationSession, loadIterationPlan, getIterationSession,
  reserveIterationAttempt, recordIterationPhase, verifyIterationAuthority, finishIterationSession} from './iteration-authority.js';
import {checkModelSettings, checkProposal, invokeIterationModel, readCandidateSources,
  candidatePatch, writeCandidatePatch, callIterationBridge} from './iteration-services.js';
import {canonicalJSON, digest} from '../../rsi/records/index.js';
import {proposerHistory} from '../../rsi/store/ledger.js';
import {measuredMetric} from './ttft.js';

const buildFields = ['source_checkout','source_revision','build_image','docker_socket','docker_data_root',
  'runtime_oci_layout','runtime_manifest_digest','target_arch','timeout_s'];
const optionalBuildFields = ['cgroup_parent'];
const recipeFiles = ['build-llama-server.sh','aarch64-cuda13.toolchain.cmake']
  .map(name => 'jiuwenswarm/factory/labkit/cross/' + name);
function fields(obj, required, optional = []) {
  if (!obj || typeof obj !== 'object' || required.some(k => !Object.hasOwn(obj,k)) ||
      Object.keys(obj).some(k => !required.includes(k) && !optional.includes(k))) {
    throw new Error('Expected fields: ' + required.join(', '));
  }
}

export async function approveIteration({controller,config,approval}) {
  fields(approval,['reproduction_key','mutable_paths','deadline','max_attempts','attempt_cost','session_cost','host']);
  const host = approval.host;
  fields(host,['proposer','critic','build']);
  for (const role of ['proposer','critic']) fields(host[role],['url','model','max_output_tokens']);
  checkModelSettings(host);
  fields(host.build,buildFields,optionalBuildFields);
  if (host.build.target_arch !== 'arm64' || !Number.isSafeInteger(host.build.timeout_s) ||
      host.build.timeout_s < 1 || host.build.timeout_s > 86400) throw new Error('Expected a bounded Spark cross-build');
  if (!Array.isArray(approval.mutable_paths) || !approval.mutable_paths.length ||
      !approval.mutable_paths.every(p => recipeFiles.includes(p))) throw new Error('This adapter executes the stock Spark cross-build recipe');
  if (!/^sha256:[a-f0-9]{64}$/.test(host.build.build_image) || !/^sha256:[a-f0-9]{64}$/.test(host.build.runtime_manifest_digest) ||
      !/^[a-f0-9]{40}$/.test(host.build.source_revision)) throw new Error('Pin the local toolchain image, runtime OCI manifest and llama.cpp revision');
  const job = listReproductions(controller).find(job => job.key === approval.reproduction_key);
  if (job?.status !== 'opened') throw new Error('Choose an opened, independently reproduced opportunity');
  const state = controller.status();
  const diagnosis = state.sessions[state.operations[job.key].sessionId];
  const repro = controller.store.resolve(job.plan_ref).payload.content;
  const base = controller.store.resolve(repro.parent_ref).payload.factory_revision;
  const plan = {...approval,schema:'software-factory-rsi/m2-iteration-plan/1',authority:'private_development_screening',
    base_revision:base,opportunity_ref:job.opportunity_ref,reproduction_ref:job.reproduction_ref,
    parent_ref:repro.parent_ref,profile_ref:repro.profile_ref,environment_ref:repro.environment_ref,
    budget_ref:state.budgetRef,map_ref:diagnosis.mapRef,policy_ref:diagnosis.policyRef,adapter_ref:diagnosis.adapterRef};
  if (!repro.selector?.lab?.name) throw new Error('Reproduction must name the independent Lab');
  const planRef = approveIterationPlan({controller,plan});
  const session = openIterationSession({controller,planRef});
  return {session_id:session.id,status:session.status,plan_ref:planRef,factory_checkout:config.factoryPath};
}

import {sessionFactoryContext} from '../../rsi/skills/factory-context.js';
const payload = (controller, ref) => controller.store.resolve(ref).payload.content;
function phaseRef(attempt, phase) {
  return attempt.history.find(event => event.to === phase)?.result.ref;
}
function pinnedSkill(controller, session, name) {
  const skill = session.improverRefs.map(ref => payload(controller,ref)).find(s => s?.name === name);
  if (!skill) throw new Error('Missing pinned ' + name + ' skill');
  return skill;
}

// Only development measurements and candidate feedback are exposed to the models.
// The independent Lab keeps its report; neither actor can write or score it.
function developmentContext(controller, session, plan, role) {
  const proof = controller.readOpportunityReproduction(plan.reproduction_ref).payload;
  return {factory:sessionFactoryContext(controller,session),object:session.objectId,symptom:session.symptom,revision:plan.base_revision,
    metric:proof.measurement.metric.quantity,unit:proof.measurement.metric.unit,
    reproduced_value:proof.measurement.metric.value,baseline_value:proof.baseline.metric.value,
    memory:controller.memoryContext(role,{targetName:session.objectId}),
    ledger:proposerHistory(controller.store.ledger(),{targetRef:plan.parent_ref,profile:controller.profile})
      .map(({outcome,reason}) => ({outcome:outcome ?? null,reason:reason ?? null})).slice(-8),
    prior_attempts:session.attempts.slice(0,-1).map(attempt => {
      const proposed = phaseRef(attempt,'proposed');
      const end = attempt.history.at(-1);
      return {number:attempt.number,phase:attempt.phase,
        hypothesis:proposed ? payload(controller,proposed).hypothesis : null,feedback:end?.result.feedback ?? null};
    })};
}

export function screeningFeedback(report, repro, parentMetric) {
  const select = cell => {
    const rows = report.results.filter(row => row.test_id === cell.test_id && row.metric === cell.metric &&
      row.arm === cell.arm && (row.request ?? null) === (cell.request ?? null) && row.unit === cell.unit);
    if (rows.length !== 1) throw new Error('Expected one comparable measurement for ' + cell.metric);
    return measuredMetric(rows[0],{aggregation:cell.aggregation},null,cell.metric).value;
  };
  try {
    if (!report.valid || report.verdict !== 'pass' || report.outcome !== 'completed') throw new Error('Lab returned ' + report.verdict);
    const {producer,selector} = repro;
    const setup = {profile:report.setup?.profile ?? null,runner:report.setup?.runner ?? null,deviations:report.setup?.deviations ?? []};
    if (parentMetric?.conditions?.report_setup && canonicalJSON(setup) !== canonicalJSON(parentMetric.conditions.report_setup)) {
      throw new Error('Lab setup differs from the reproduced parent');
    }
    for (const guard of producer.mandatory_checks) {
      const checks = report.checks.filter(row => row.test_id === guard.test_id &&
        row.check === guard.check && row.arm === producer.arm);
      if (checks.length !== 1 || checks[0].verdict !== 'pass') throw new Error('Missing or failed check: ' + guard.check);
    }
    for (const guard of producer.guards) {
      const value = select(guard);
      if (value < guard.minimum || value > guard.maximum) throw new Error('Guard crossed: ' + guard.metric);
    }
    // Legacy TTFT selectors omit the unit. The observed parent still records it.
    const unit = selector.unit ?? parentMetric?.unit;
    const measured = select({...producer,unit,aggregation:selector.aggregation});
    if (!Number.isFinite(parentMetric?.value) || parentMetric.quantity !== producer.metric || parentMetric.unit !== unit ||
        !['lower','higher'].includes(parentMetric.direction)) throw new Error('Missing comparable reproduced parent metric');
    const improved = parentMetric.direction === 'lower' ? measured < parentMetric.value : measured > parentMetric.value;
    return {passed:improved,metric:producer.metric,unit,value:measured,parent_value:parentMetric.value,
      direction:parentMetric.direction,...(improved ? {} : {reason:'Candidate did not improve on the reproduced parent'})};
  } catch (e) {return {passed:false,reason:e.message};}
}

export async function runIteration({controller,config,sessionId,once=false,python='python3',
  model=invokeIterationModel,bridge=callIterationBridge}) {
  const key = {controller,sessionId};
  let session = getIterationSession(key);
  const plan = loadIterationPlan({controller,planRef:session.iteration.planRef});
  const repro = payload(controller,session.iteration.reproductionPlanRef);
  const directory = path.join(controller.store.directory,'private-iterations',digest(sessionId));
  const destination = {target:repro.producer,factory_home:path.join(directory,'factory'),expected_lab:repro.selector.lab,
    lab_profile:repro.selector.lab_profile ?? null,hardware_ref:repro.selector.hardware_ref,
    environment_ref:repro.selector.environment_ref};
  let checkedRuntime = false;
  async function preflight() {
    if (checkedRuntime) return;
    const ready = await bridge('private_build',{...plan.host.build,operation:'preflight',
      factory_checkout:config.factoryPath,base_revision:plan.base_revision,deadline:plan.deadline},python,30000);
    if (ready.status !== 'ready') throw new Error('Private PC runtime is unavailable');
    const lab = await bridge('candidate_delivery',{...destination,operation:'preflight'},python,180000);
    if (lab.state !== 'ready') throw new Error('Approved Lab template or destination is unavailable');
    checkedRuntime = true;
  }
  const view = (status,extra={}) => ({session_id:sessionId,status,...extra});
  function close(reason) {
    session = getIterationSession(key);
    const outcome = session.attempts.some(a => a.phase === 'candidate') ? 'UNEVALUATED_CANDIDATE' : 'NO_IMPROVEMENT';
    return view(finishIterationSession({...key,outcome,result:{reason}}).status,{reason});
  }
  for (;;) {
    session = getIterationSession(key);
    if (session.status !== 'iterating') return view(session.status);
    let attempt = session.attempts.at(-1);
    if (!attempt || ['candidate','rejected','failed'].includes(attempt.phase)) {
      if (controller.now() >= Date.parse(plan.deadline)) return close('Approved screening window ended');
      if (session.attempts.length >= plan.max_attempts ||
          Object.entries(plan.attempt_cost).some(([k,v]) => session.spent[k] + v > plan.session_cost[k])) {
        return close('Approved attempt or resource limit reached');
      }
      verifyIterationAuthority(key);
      await preflight();
      try {attempt = reserveIterationAttempt({...key,number:session.attempts.length+1});}
      catch (e) {if (['BUDGET_EXHAUSTED','ITERATION_LIMIT'].includes(e.code)) return close(e.message); throw e;}
    }
    const number = attempt.number;
    const dir = path.join(directory,String(number));
    const phase = (from,to,result={},refs=[]) => {
      attempt = recordIterationPhase({...key,number,from,to,result,refs});
      return attempt;
    };
    const save = (type,data,refs,role='controller') => artifact(controller,type,data,refs,role);
    const authority = () => verifyIterationAuthority(key);
    const response = (status,extra={}) => view(status,{attempt:number,...extra});
    if (['proposing','reviewing','outcome_unknown'].includes(attempt.phase)) {
      return response('awaiting_model_reconciliation',{phase:attempt.phase});
    }
    if (attempt.phase === 'reserved' || attempt.phase === 'proposed') {
      if (controller.now() >= Date.parse(plan.deadline)) {
        phase(attempt.phase,'failed',{feedback:'Approved window ended before the next model call'});
        return close('Approved screening window ended');
      }
      const proposing = attempt.phase === 'reserved';
      const role = proposing ? 'proposer' : 'critic';
      const pending = proposing ? 'proposing' : 'reviewing';
      authority();
      await preflight();
      const context = developmentContext(controller,getIterationSession(key),plan,role);
      const author = payload(controller,session.target.author_declaration_ref);
      context.sources = await readCandidateSources(config,plan,author.files);
      const proposalRef = phaseRef(attempt,'proposed');
      if (!proposing) context.proposal = payload(controller,proposalRef);
      const skill = pinnedSkill(controller,session,proposing ? 'make-change' : 'critic');
      const claimed = phase(attempt.phase,pending);
      if (!claimed.applied) return response('awaiting_model_reconciliation',{phase:pending});
      let output;
      try {
        output = await model({role,host:plan.host,skill,context,attemptCost:plan.attempt_cost,deadline:plan.deadline});
      } catch (e) {
        phase(pending,'outcome_unknown',{reason:'Model invocation could not be reconciled'});
        throw e;
      }
      if (proposing && output?.stop === true && typeof output.reason === 'string') {
        phase(pending,'rejected',{feedback:output.reason});return close(output.reason);
      }
      if (proposing) {
        try {checkProposal(output,plan.mutable_paths);}
        catch (e) {phase(pending,'rejected',{feedback:e.message});if (once) return response('rejected',{reason:e.message});continue;}
        const ref = save('m2_iteration_proposal',output,[session.iteration.planRef],role);
        phase(pending,'proposed',{ref},[ref]);
      } else {
        const ref = save('m2_iteration_review',output,[proposalRef],role);
        const accepted = output?.verdict === 'pass' && typeof output.reason === 'string' && output.reason.trim();
        phase(pending,accepted ? 'approved' : 'rejected',{ref,feedback:output?.reason ?? 'Invalid critic review'},[ref]);
        if (!accepted && once) return response('rejected',{review_ref:ref});
      }
      continue;
    }
    if (attempt.phase === 'approved') {
      const proposalRef = phaseRef(attempt,'proposed');
      const proposal = payload(controller,proposalRef);
      const patch = candidatePatch(dir,proposal);
      const attemptRoot = path.join(dir,'build');
      const input = {...plan.host.build,factory_checkout:config.factoryPath,base_revision:plan.base_revision,
        allowed_paths:plan.mutable_paths,attempt_root:attemptRoot,...patch,deadline:plan.deadline};
      let build;
      try {
        build = await bridge('private_build',{...input,operation:'lookup'},python,180000);
        if (build.status === 'not_found') {
          const seconds = Math.min(plan.host.build.timeout_s,Math.floor((Date.parse(plan.deadline)-controller.now())/1000));
          if (seconds < 1) throw new Error('Approved window ended before compilation');
          authority();
          await writeCandidatePatch(dir,proposal);
          await mkdir(attemptRoot,{recursive:true,mode:0o700});
          authority();
          build = await bridge('private_build',{...input,operation:'build'},python,(seconds+60)*1000);
        }
      } catch (e) {
        if (e.uncertain) return response('awaiting_build_reconciliation',{reason:e.message});
        if (e.code) throw e;
        phase('approved','failed',{feedback:e.message});if (once) return response('failed',{reason:e.message});continue;
      }
      if (build.status !== 'succeeded' || build.base_revision !== plan.base_revision || build.patch_sha256 !== patch.patch_sha256 ||
          build.target_arch !== plan.host.build.target_arch || !build.engine?.sha256) throw new Error('PC build lineage mismatch');
      const ref = save('m2_iteration_build',build,[proposalRef,phaseRef(attempt,'approved')]);
      phase('approved','built',{ref},[ref]);
    }
    if (attempt.phase !== 'built' && attempt.phase !== 'submitted') throw new Error('Unexpected iteration phase ' + attempt.phase);
    const buildRef = phaseRef(attempt,'built');
    const build = payload(controller,buildRef);
    const delivery = {...destination,build,identity:{base_revision:plan.base_revision,
      result_revision:build.result_revision,patch_sha256:build.patch_sha256,target_arch:build.target_arch},
      idem_key:attempt.id,
      spark_time_h:plan.attempt_cost.spark_time_h,deadline:plan.deadline};
    // Look up a possibly completed publication before testing authority to submit new work.
    let receipt = await bridge('candidate_delivery',{...delivery,operation:'lookup'},python,180000);
    if (attempt.phase === 'built' && ['not_found','unpublished','deferred_busy'].includes(receipt.state)) {
      if (controller.now() >= Date.parse(plan.deadline)) {
        phase('built','failed',{feedback:'Approved window ended before publication'});
        return close('Approved screening window ended');
      }
      authority();
      const publicationMs = Math.min(2147483647,Date.parse(plan.deadline)-controller.now()+60000);
      receipt = await bridge('candidate_delivery',{...delivery,operation:'submit'},python,publicationMs);
    }
    if (receipt.request_id && !['not_found','unpublished','deferred_busy'].includes(receipt.state) && attempt.phase === 'built') {
      const {report, ...publication} = receipt;
      const ref = save('m2_iteration_submission',publication,[buildRef]);
      phase('built','submitted',{ref,request_id:receipt.request_id},[ref]);
    }
    if (receipt.state === 'reported' && attempt.phase === 'submitted') {
      const ref = save('m2_iteration_report',receipt,[phaseRef(attempt,'submitted')]);
      const feedback = screeningFeedback(receipt.report,repro,controller.readOpportunityReproduction(plan.reproduction_ref).payload.measurement.metric);
      const state = feedback.passed ? 'candidate' : 'failed';
      phase('submitted',state,{ref,feedback},[ref]);
      if (once) return response(state,{request_id:receipt.request_id,report_ref:ref});
      continue;
    }
    if (['rejected','failed','cancelled'].includes(receipt.state)) {
      const ref = save('m2_iteration_lab_outcome',receipt,[buildRef]);
      phase(attempt.phase,'failed',{ref,feedback:receipt.state},[ref]);
      if (once) return response('failed',{request_id:receipt.request_id});
      continue;
    }
    if (once || controller.now() >= Date.parse(plan.deadline)) return response('awaiting_lab',{state:receipt.state,request_id:receipt.request_id});
    await sleep(Math.min(15000,Date.parse(plan.deadline)-controller.now()));
  }
}
