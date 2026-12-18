// Manual native scope transfer. The existing token grant and completed work remain in custody.
import {DatabaseSync} from 'node:sqlite';
import {validQualificationConfirmationAmendment,validQualificationOptimization} from '../rsi/core/controller.js';
import {canonicalJSON,digest} from '../rsi/records/index.js';
import {qualificationRoute,performanceStudyState} from './qualification-wave.mjs';
import {confirmationArms,confirmationOrder} from './confirmation-study.mjs';
import {prepareStudyOptimization} from './prepare-study-optimization.mjs';
import {prepareStudyConfirmation} from './prepare-study-confirmation.mjs';

const same=(a,b)=>digest(a)===digest(b);
const frozenFields=['factory_id','case_id','study_id','performance_study','selection','bindings','runtime_options',
  'runtime_slot','workloads_sha256','worker_root','factory_home','manager_url','manager_config'];
const optimizedFields=frozenFields.filter(key=>!['selection','bindings','runtime_options'].includes(key));
const continuationFields=frozenFields.filter(key=>!['selection','runtime_options'].includes(key));
const identity=({route,pin})=>({id:route.study_id,case_id:route.case_id,enrollment_sha256:pin});

function assertApprovedMatrix(route,grant) {
  const context=route.prediction_context;
  const db=new DatabaseSync(context.database,{readOnly:true});
  try {
    const record=db.prepare('SELECT approval_subject,grant_digest FROM matrix_prediction_campaign WHERE scope=?')
      .get(context.scope);
    const active=db.prepare(`SELECT method,revision FROM prediction_activations WHERE scope=? AND boundary<=?
      ORDER BY boundary DESC LIMIT 1`).get(context.scope,context.approval_start_boundary??context.boundary_number);
    if (!record || record.approval_subject!==route.approval_subject || record.grant_digest!==digest(canonicalJSON(grant).replace(/[^\x00-\x7e]/g,c=>'\\u'+c.charCodeAt(0).toString(16).padStart(4,'0'))) ||
        !active || !same(active,context.expected_policy))
      throw Error('The exact human decision has not admitted and activated the successor matrix policy');
  } finally {db.close();}
}

export function transferStudyScope(c,input) {
  const previous=qualificationRoute(input.previous_enrollment), successor=qualificationRoute(input.successor_enrollment);
  const {route,pin}=successor;
  const {grant,matrix_grant}=input;
  const optimization=route.performance_phase==='optimization';
  const continuing=optimization && route.performance_optimization?.continuation!==undefined;
  const reuseMenu=continuing && route.performance_optimization.continuation?.axes?.length===0;
  const exactFields=reuseMenu?frozenFields:continuing?continuationFields:optimization?optimizedFields:frozenFields;
  if (previous.pin!==input.previous_enrollment_sha256 || pin!==input.successor_enrollment_sha256 ||
      route.factory_id!==c.factoryId || !route.performance_study ||
      exactFields.some(key=>!same(previous.route[key],route[key])) || route.fixed_control ||
      (!optimization && route.allowed_actions.some(action=>!previous.route.allowed_actions.includes(action))) ||
      !grant || Object.keys(grant).length!==3 || typeof grant.approval_id!=='string' || !grant.approval_id.trim() ||
      typeof grant.operator_id!=='string' || !grant.operator_id.trim())
    throw Error('Successor must retain the exact Factory, study, case, physical experiment and human grant');
  return c.store.transaction(()=>{
    c.refresh();
    const phase=route.performance_phase??'search';
    const study=performanceStudyState(c,route);
    const budget=c.status().budget;
    const scoped=budget?.study_scope;
    const already=same(scoped??null,identity(successor));
    if (!already && route.max_jobs>study.remaining)
      throw Error('Successor exceeds the remaining physical allocation');
    const previousDecision=c.store.events({type:'qualification_study_scope_transferred'}).findLast(({payload})=>
      payload.factory_id===c.factoryId && payload.budget_id===input.budget_id &&
      payload.successor.enrollment_sha256===previous.pin)?.payload;
    const confirmationAmendment=route.confirmation_amendment;
    if (confirmationAmendment!==undefined && (phase!=='confirmation' ||
        !validQualificationConfirmationAmendment(confirmationAmendment)))
      throw Error('Invalid same-pack confirmation amendment');
    const followthrough=phase==='search' ? route.confirmation_followthrough : previousDecision?.followthrough;
    if (followthrough && (!/^[a-f0-9]{64}$/.test(followthrough.control_job_id??'') ||
        followthrough.selection_rule!=='best_passing_same_pack_q4_under_approved_policy' ||
        !same(followthrough.order,confirmationOrder(2))))
      throw Error('Confirmation follow-through must pin the preregistered Q4 control, deterministic challenger and ABBA order');
    if (phase==='confirmation') {
      if (successor.confirmation.policy.revision!==input.candidate_revision)
        throw Error('Confirmation must retain the exact qualified candidate');
      if (confirmationAmendment) {
        const allocation=route.performance_study;
        if (!followthrough || !previousDecision || previousDecision.phase!=='search' ||
            !same(previousDecision.qualification_ref,input.qualification_ref) ||
            previousDecision.candidate_revision!==input.candidate_revision ||
            previous.route.prediction_context.generated_candidate?.revision!==input.candidate_revision ||
            grant.subject_sha256!==pin || grant.approval_id===previousDecision.approval_id ||
            input.decision_ref===previousDecision.decision_ref ||
            confirmationAmendment.approval_id!==grant.approval_id ||
            confirmationAmendment.operator_id!==grant.operator_id || confirmationAmendment.decision_ref!==input.decision_ref ||
            budget?.id!==input.budget_id || budget.expires_at!==input.expires_at ||
            (previous.route.performance_phase??'search')!=='search' ||
            route.max_jobs!==4 || allocation.confirmation_jobs!==4)
          throw Error('Confirmation amendment must name the exact successor, active candidate, allowance and distinct human decision');
        if (!already) {
          if (!same(scoped??null,identity(previous)) || study.stage!=='confirmation' || study.remaining!==4)
            throw Error('Confirmation amendment requires an active search enrollment and four remaining confirmation jobs');
          assertApprovedMatrix(previous.route,{subject_sha256:previousDecision.approval_subject,
            approval_id:previousDecision.approval_id,operator_id:previousDecision.operator_id});
          const exact=prepareStudyConfirmation(c.store,previous,route.performance_confirmation.control_job_id,
            'best',route.factory_task_home,confirmationAmendment);
          if (!same(exact.matched,route)) throw Error('Confirmation draft differs from the approved same-pack ABBA derivation');
        }
      } else if (followthrough) {
        if (grant.subject_sha256!==previousDecision.approval_subject || grant.approval_id!==previousDecision.approval_id ||
            grant.operator_id!==previousDecision.operator_id || input.decision_ref!==previousDecision.decision_ref)
          throw Error('Confirmation must reuse the recorded policy and follow-through authorization');
        if (!already) {
          const exact=prepareStudyConfirmation(c.store,previous,followthrough.control_job_id,'best',route.factory_task_home);
          if (!same(exact.matched,route)) throw Error('Confirmation draft differs from the exact authorized ABBA derivation');
        }
      } else if (grant.subject_sha256!==pin) {
        throw Error('Approval must name the exact matched enrollment when follow-through was not granted');
      }
      confirmationArms(c,route,successor.confirmation);
    } else if (optimization) {
      const authority=route.performance_optimization;
      const previousAuthority=continuing?previousDecision?.performance_optimization:previousDecision?.confirmation_amendment;
      const priorJobs=previousAuthority?.continuation?.previous_jobs??0;
      const inherited=continuing ? previousDecision?.phase==='optimization' && validQualificationOptimization(previousAuthority) &&
        authority.continuation.previous_jobs>priorJobs &&
        authority.continuation.previous_jobs-priorJobs<=previousAuthority.max_jobs &&
        authority.continuation.source_enrollment_sha256===previous.pin &&
        previousAuthority?.source_confirmation_enrollment_sha256===authority.source_confirmation_enrollment_sha256 &&
        previousDecision.matrix_approval_subject===previous.route.approval_subject &&
        same(previousAuthority,previous.route.performance_optimization) :
        previousDecision?.phase==='confirmation' && authority.source_confirmation_enrollment_sha256===previous.pin;
      if (!validQualificationOptimization(authority) || !inherited || !previousAuthority ||
          previousAuthority.model_sha256!==authority.model_sha256 || grant.approval_id===previousDecision.approval_id ||
          input.decision_ref===previousDecision.decision_ref ||
          route.max_jobs!==authority.max_jobs || grant.subject_sha256!==pin ||
          authority.approval_id!==grant.approval_id || authority.operator_id!==grant.operator_id ||
          authority.decision_ref!==input.decision_ref || !matrix_grant || Object.keys(matrix_grant).length!==3 ||
          matrix_grant.subject_sha256!==route.approval_subject || matrix_grant.approval_id!==grant.approval_id ||
          matrix_grant.operator_id!==grant.operator_id || !same(previousDecision.qualification_ref,input.qualification_ref) ||
          previousDecision.candidate_revision!==input.candidate_revision ||
          !same(previous.route.prediction_context.expected_policy,route.prediction_context.expected_policy) ||
          route.prediction_context.generated_candidate?.revision!==input.candidate_revision ||
          budget?.id!==input.budget_id || budget.expires_at!==input.expires_at)
        throw Error('Optimization requires the exact approved enrollment, active confirmed predictor, original allowance and a new native grant');
      if (!already) {
        if (!same(scoped??null,identity(previous)) || study.stage!=='optimization' || study.remaining!==route.max_jobs)
          throw Error('Optimization requires the exact active predecessor and available additional physical slots');
        if (continuing) assertApprovedMatrix(previous.route,{subject_sha256:previousDecision.matrix_approval_subject,
          approval_id:previousDecision.approval_id,operator_id:previousDecision.operator_id});
        const exact=prepareStudyOptimization(c.store,previous,route.factory_task_home,authority);
        if (!same(exact.optimization,route)) throw Error('Optimization enrollment differs from verified confirmation and Q2 native scope');
        assertApprovedMatrix(route,matrix_grant);
      }
    } else {
      const context=route.prediction_context;
      if (grant.subject_sha256!==route.approval_subject ||
          context.generated_candidate?.revision!==input.candidate_revision ||
          context.incumbent_method!=='additive' || !same(context.methods,['additive','rsi_generated','stock']))
        throw Error('Search successor must be the exact operator-approved earned challenger trial');
      assertApprovedMatrix(route,grant);
    }
    return c.transferQualificationStudyScope({budget_id:input.budget_id,expires_at:input.expires_at,
      previous:identity(previous),successor:identity(successor),phase,qualification_ref:input.qualification_ref,
      candidate_revision:input.candidate_revision,decision:input.decision,decision_ref:input.decision_ref,
      approval_subject:grant.subject_sha256,approval_id:grant.approval_id,operator_id:grant.operator_id,
      ...(optimization?{performance_optimization:route.performance_optimization,matrix_approval_subject:matrix_grant.subject_sha256}:
        confirmationAmendment?{confirmation_amendment:confirmationAmendment}:followthrough?{followthrough}:{})},{role:'human'});
  });
}
