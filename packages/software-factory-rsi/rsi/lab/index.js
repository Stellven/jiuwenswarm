import { ensure } from '../core/errors.js';
import { exactRef, sameRef, assertOperationReady, validateMutationRequest, validateReceipt } from '../adapters/index.js';
export { createAttestationVerifier, canonicalJSON, attestationBytes } from './trust.js';
const present=(o,k)=>o && Object.hasOwn(o,k);
const required=(o,k)=>ensure(present(o,k),'INVALID_INPUT',`Missing field ${k}`);
function experimentProfile(profile) {
  const p=profile?.experiment;
  ensure(p && typeof p.missing_limit==='number' && Number.isFinite(p.missing_limit) && p.missing_limit>=0 && p.missing_limit<=1 && Number.isSafeInteger(p.paired_blocks_min) && p.paired_blocks_min>0 && Number.isSafeInteger(p.speed_repeats) && p.speed_repeats>0 && p.run_size?.qualify_or_promote==='full','INVALID_INPUT','Complete experiment limits and full qualification policy are required');
  return p;
}
export function validateMetric(metric) {
  ensure(metric && ['measured','unavailable','invalid','not_applicable'].includes(metric.status),'INVALID_INPUT','Explicit metric status required');
  for(const k of ['quantity','unit','boundary','aggregation','direction','value','samples','conditions']) required(metric,k);
  ensure(['higher','lower','neutral'].includes(metric.direction),'INVALID_INPUT','Unknown metric direction');
  ensure(metric.status==='measured' ? typeof metric.value==='number' && Number.isFinite(metric.value) : metric.value===null,'INVALID_INPUT','Only measured metrics have numeric values; unavailable/invalid is null');
  ensure(Array.isArray(metric.samples),'INVALID_INPUT','Metric samples required');
  if(metric.aggregation==='rate') ensure(Number.isSafeInteger(metric.denominator) && metric.denominator>0,'INVALID_INPUT','Rate denominator required');
  return metric;
}
export function validateExperimentRequest(request,{profile,purpose='diagnosis',now=Date.now(),pilot,pilotRef}={}) {
  experimentProfile(profile);
  ensure(request && ['engine','factory','improver'].includes(request.kind),'INVALID_INPUT','Experiment kind required');
  ensure(Number.isFinite(Date.parse(request.frozen_at)) && Date.parse(request.frozen_at)<=now,'INVALID_INPUT','Experiment must be frozen before dispatch');
  ensure(exactRef(request.arms?.A) && exactRef(request.arms?.B) && typeof request.arms.differs_in==='string' && request.arms.differs_in.length,'INVALID_INPUT','Two exact arms and one intervention required');
  ensure(exactRef(request.environment_ref),'INVALID_INPUT','Frozen environment reference required');
  ensure(request.environment && ['machine_ref','configuration_ref'].every(k=>exactRef(request.environment[k])) && ['model','tokenizer','runtime','os','launch_options'].every(k=>present(request.environment,k)),'INVALID_INPUT','Frozen environment controls required');
  ensure(exactRef(request.arm_images?.A) && exactRef(request.arm_images?.B),'INVALID_INPUT','Exact images for both arms must be frozen');
  const expected=['qualification','promotion','confirmation'].includes(purpose)?profile.experiment.run_size.qualify_or_promote:request.kind==='engine'?profile.experiment.run_size.engine_experiment:null;
  ensure(!expected || request.run_size===expected,'INVALID_INPUT',`Run size must be ${expected}`);
  ensure(request.run_size!=='smoke' || purpose==='pilot','INVALID_INPUT','Smoke evidence is never scored');
  for(const k of ['held_equal','guards','required_returns','stop_rules']) ensure(Array.isArray(request[k]) && request[k].length,'INVALID_INPUT',`${k} must be frozen`);
  ensure(request.target && typeof request.target.margin==='number' && Number.isFinite(request.target.margin),'INVALID_INPUT','Target margin must be configured');
  ensure(request.guards.every(g=>typeof g.quantity==='string' && typeof g.limit==='number' && Number.isFinite(g.limit)),'INVALID_INPUT','Guard limits must be configured');
  ensure(request.workloads && exactRef(request.workloads.development) && exactRef(request.workloads.confirmation),'INVALID_INPUT','Development and held-out handles required');
  ensure(!sameRef(request.workloads.development,request.workloads.confirmation),'INVALID_INPUT','Held-out split must differ from development');
  ensure(request.protocol?.profiler_attached===false && request.protocol.order==='alternate','INVALID_INPUT','Scored protocol must alternate without a profiler');
  ensure(Number.isSafeInteger(request.protocol.blocks) && request.protocol.blocks>=profile.experiment.paired_blocks_min,'INVALID_INPUT','Insufficient paired blocks');
  ensure(Number.isSafeInteger(request.protocol.warmup_discard) && request.protocol.warmup_discard>=0 && present(request.protocol,'retry_policy'),'INVALID_INPUT','Warmup and retry policy must be frozen');
  if(request.target.speed===true) ensure(request.protocol.repeats?.speed>=profile.experiment.speed_repeats,'INVALID_INPUT','Insufficient speed repetitions');
  ensure(sameRef(request.protocol.pilot_ref,pilotRef) && pilot && pilot.producer_role==='lab' && sameRef(pilot.environment_ref,request.environment_ref),'INVALID_INPUT','Independent pilot evidence must resolve');
  ensure(pilot.controls?.valid==='pass' && pilot.controls?.wrong==='fail' && pilot.controls?.partial==='fail','INVALID_INPUT','Pilot controls did not behave as expected');
  ensure(typeof pilot.noise==='number' && Number.isFinite(pilot.noise) && pilot.noise>=0 && typeof pilot.collector_overhead==='number' && Number.isFinite(pilot.collector_overhead) && pilot.collector_overhead>=0 && request.target.margin>pilot.noise,'INVALID_INPUT','Pilot noise/overhead must be measured and the margin measurable');
  ensure(request.required_returns.every(t=>typeof t.item==='string' && ['T1','T2','T3','CAL'].includes(t.tier)),'INVALID_INPUT','Telemetry tiers must be recognized');
  ensure(request.budget && Object.values(request.budget).every(v=>typeof v==='number' && Number.isFinite(v) && v>=0),'INVALID_INPUT','Frozen experiment budget required');
  return request;
}
export function validateEvidenceBundle(bundle,{request,requestRef,profile,purpose='diagnosis'}={}) {
  experimentProfile(profile);
  ensure(bundle && request && profile?.experiment,'INVALID_INPUT','Evidence requires its frozen request and profile');
  ensure(sameRef(bundle.request_ref,requestRef),'INVALID_INPUT','Evidence does not match frozen request');
  ensure(bundle.run_size===request.run_size && (!['qualification','promotion','confirmation'].includes(purpose) || bundle.run_size===profile.experiment.run_size.qualify_or_promote),'INVALID_INPUT','Evidence run size does not qualify');
  ensure(bundle.run_size!=='smoke','INVALID_INPUT','Pilot/smoke evidence cannot be scored');
  ensure(bundle.producer_role==='lab' && bundle.proposer_scored!==true,'NOT_ALLOWED','Only independent lab evidence is usable');
  ensure(Array.isArray(bundle.runs) && bundle.runs.length && Array.isArray(bundle.metrics),'INVALID_INPUT','Raw runs and metrics required');
  for(const m of bundle.metrics) validateMetric(m);
  const ids=new Set(), arms={A:[],B:[]};
  for(const run of bundle.runs) {
    ensure(typeof run.id==='string' && !ids.has(run.id),'INVALID_INPUT','Duplicate or missing trial id'); ids.add(run.id);
    ensure(arms[run.arm] && ['completed','candidate_failure','measurement_invalid','unresolved'].includes(run.status),'INVALID_INPUT','Trial status or arm invalid'); arms[run.arm].push(run);
    ensure(sameRef(run.arm_ref,request.arms[run.arm]) && sameRef(run.environment_ref,request.environment_ref),'INVALID_INPUT','Run identity or environment mismatch');
    ensure(run.environment && exactRef(run.environment.image_ref) && exactRef(run.environment.configuration_ref) && exactRef(run.environment.machine_ref),'INVALID_INPUT','Run environment identities required');
    for(const k of ['model','tokenizer','runtime','os','launch_options']) required(run.environment,k);
    for(const k of ['model','tokenizer','runtime','os','launch_options']) ensure(JSON.stringify(run.environment[k])===JSON.stringify(request.environment[k]),'INVALID_INPUT',`Run differs from frozen ${k}`);
    for(const k of ['configuration_ref','machine_ref']) ensure(sameRef(run.environment[k],request.environment[k]),'INVALID_INPUT',`Run differs from frozen ${k}`);
    ensure(sameRef(run.environment.image_ref,request.arm_images?.[run.arm]),'INVALID_INPUT','Image differs from frozen arm');
    ensure(run.profiler_attached===false && run.diagnostic_image===false && run.pilot===false && run.warmup_discard===request.protocol.warmup_discard,'INVALID_INPUT','Profiling, pilot or mismatched protocol cannot score');
    ensure(typeof run.health_check_passed==='boolean' && (run.health_check_passed || run.status==='measurement_invalid'),'INVALID_INPUT','Unhealthy machine produces invalid measurement');
    ensure(Number.isFinite(Date.parse(run.started_at)) && Date.parse(run.started_at)>=Date.parse(request.frozen_at),'INVALID_INPUT','Trial precedes experiment freeze');
    ensure(Number.isSafeInteger(run.block) && run.block>=0 && run.block<request.protocol.blocks && run.order===(run.arm===(run.block%2===0?'A':'B')?0:1),'INVALID_INPUT','Trial must follow frozen alternating paired order');
    ensure(typeof run.missing==='boolean','INVALID_INPUT','Missing trial status must be explicit');
    ensure(run.counts && Number.isSafeInteger(run.counts.sent) && run.counts.sent>0 && Number.isSafeInteger(run.counts.completed) && run.counts.completed>=0 && run.counts.completed<=run.counts.sent,'INVALID_INPUT','All requests must remain in denominator');
    ensure(run.denominator===run.counts.sent,'INVALID_INPUT','Dropped requests cannot shrink denominator');
    required(run,'costs'); ensure(run.costs && Object.values(run.costs).every(c=>c===null || typeof c==='number' && Number.isFinite(c) && c>=0),'INVALID_INPUT','Costs are numeric or explicitly unknown');
    if(run.status==='candidate_failure') ensure(run.score===0,'INVALID_INPUT','Candidate failure must count as zero');
    if(['measurement_invalid','unresolved'].includes(run.status)) ensure(run.score===null,'INVALID_INPUT','Invalid/unresolved measurements are never zero');
    ensure(Array.isArray(run.telemetry),'INVALID_INPUT','Explicit telemetry required');
    for(const item of request.required_returns) { const matches=run.telemetry.filter(t=>t.item===item.item && t.tier===item.tier); ensure(matches.length===1,'INVALID_INPUT',`Missing or duplicate telemetry ${item.item}`); const m=matches[0]; ensure(['measured','unavailable','invalid'].includes(m.status) && (m.status==='measured'?typeof m.value==='number' && Number.isFinite(m.value):m.value===null),'INVALID_INPUT','Telemetry status/value mismatch'); if(m.status==='measured' && (item.tier==='CAL' || item.share_of_ceiling===true)) ensure(exactRef(m.calibration_ref) && sameRef(m.machine_ref,run.environment.machine_ref),'INVALID_INPUT','Ceiling measurement requires machine calibration'); }
  }
  const invalid=[];
  for(const arm of ['A','B']) {
    const rows=arms[arm],counts=bundle.counts?.[arm];
    ensure(counts && Number.isSafeInteger(counts.requested) && counts.requested>0,'INVALID_INPUT','Requested trial counts required');
    for(const [field,status] of [['completed','completed'],['failed','candidate_failure'],['invalid','measurement_invalid'],['pending','unresolved']]) ensure(counts[field]===rows.filter(r=>r.status===status).length,'INVALID_INPUT',`Contradictory ${arm} ${field} count`);
    ensure(rows.length===counts.requested,'INVALID_INPUT','Every requested trial must be retained');
    ensure(counts.requested===request.protocol.blocks && new Set(rows.map(r=>r.block)).size===request.protocol.blocks,'INVALID_INPUT','Exactly one trial per arm per frozen paired block is required');
    ensure(Number.isSafeInteger(counts.missing) && counts.missing===rows.filter(r=>r.missing).length && counts.missing<=counts.failed+counts.invalid+counts.pending,'INVALID_INPUT','Missing counts must equal retained trial statuses');
    if(counts.missing/counts.requested>profile.experiment.missing_limit || counts.invalid || counts.pending) invalid.push(arm);
  }
  ensure(Array.isArray(bundle.artifact_refs) && bundle.artifact_refs.every(exactRef) && present(bundle,'uncertainty') && present(bundle,'correctness') && present(bundle,'cleanup') && present(bundle,'checkpoint_history'),'INVALID_INPUT','Complete evidence artifacts and outcome records required');
  return {bundle,status:invalid.length?'invalid':bundle.runs.some(r=>r.telemetry.some(t=>t.status!=='measured' && request.required_returns.some(i=>i.item===t.item && i.required_for_question===true)))?'inconclusive':'usable',invalid_arms:invalid};
}
export function createLabBinding({adapter,manifest,environment_ref,authorize}) {
  ensure(typeof authorize==='function','NOT_ALLOWED','Controller authorization callback required');
  return Object.freeze({async submit(request,{mutationRequest,profile,purpose,pilot,pilotRef}={}) {
    assertOperationReady(manifest,'submit_lab_experiment',{environment_ref});
    validateExperimentRequest(request,{profile,purpose,pilot,pilotRef}); validateMutationRequest(mutationRequest,{expectedFactoryId:manifest.factory_id});
    ensure(mutationRequest.operation==='submit_lab_experiment','INVALID_INPUT','Wrong lab operation');
    const receipt=await authorize(mutationRequest,()=>adapter.submit_lab_experiment(request,mutationRequest));
    return validateReceipt(receipt,mutationRequest,{adapterVersion:manifest.version});
  }});
}
export function createRefereeBinding({adapter,manifest,environment_ref,authorize,verifier}) {
  ensure(typeof authorize==='function' && typeof verifier?.verifyAttestation==='function','NOT_ALLOWED','Controller authorization and referee verification required');
  return Object.freeze({verifyAttestation:verifier.verifyAttestation,recoverAttestation:verifier.recoverAttestation,async qualify(request,{mutationRequest}={}) {
    assertOperationReady(manifest,'request_qualification',{environment_ref}); validateMutationRequest(mutationRequest,{expectedFactoryId:manifest.factory_id});
    ensure(mutationRequest.operation==='request_qualification','INVALID_INPUT','Wrong referee operation');
    for(const k of ['child_ref','parent_ref','profile_ref','evidence_ref']) ensure(exactRef(request[k]),'INVALID_INPUT',`Exact ${k} required`);
    return authorize(mutationRequest,()=>adapter.request_qualification(request,mutationRequest));
  }});
}
