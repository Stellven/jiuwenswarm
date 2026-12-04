import path from 'node:path';
import { readFile, realpath } from 'node:fs/promises';
import { setTimeout as sleep } from 'node:timers/promises';
import { canonicalJSON, digest } from '../../rsi/records/index.js';
import { loadSkills } from '../../rsi/skills/index.js';
import { comparisonKey } from '../../rsi/workflow/evidence.js';
import { assessOpportunities, artifact, localSignal, prepareAssessmentTarget, reproductionRef } from './assess.js';
import { createM2ObservationAdapter, isRetryableReportEvidenceGap } from './index.js';
import { labRequestId, nativeProducer, producerBridge } from './lab-producer.js';
import { listReproductions, pollReproduction, submitReproduction } from './reproduction.js';

const same = (a,b) => canonicalJSON(a) === canonicalJSON(b);
const hash = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value);
const terminal = new Set(['opened','no_attempt','needs_review','invalid_report','failed','cancelled']);
const manifestFile = new URL('../../scripts/policy-sha256.json', import.meta.url);
const selectorOf = cell => ({run_id:cell.run_id, request_id:cell.request_id, report_pointer:cell.report_pointer});

function namespaceChild(root, child) {
  if (child === '.') return root;
  if (!/^sched-[A-Za-z0-9_.-]+$/.test(child)) throw new Error('Choose an immediate sched-* Factory home or "."');
  return (root.startsWith('/') ? path.posix : path.win32).join(root, child);
}

function normalizeGuards(guards = []) {
  if (!Array.isArray(guards)) throw new Error('Expected a list of numeric report guards');
  return guards.map(({test_id, metric, unit, aggregation, minimum, maximum}) => {
    if (![test_id,metric,unit].every(value => typeof value === 'string' && value.trim()) ||
        !['median','single'].includes(aggregation) ||
        (minimum === undefined && maximum === undefined) ||
        (minimum !== undefined && !Number.isFinite(minimum)) || (maximum !== undefined && !Number.isFinite(maximum)) ||
        (minimum !== undefined && maximum !== undefined && minimum > maximum)) throw new Error('Invalid frozen report guard');
    return {test_id,metric,unit,aggregation,...(minimum === undefined ? {} : {minimum}),...(maximum === undefined ? {} : {maximum})};
  });
}

function reportReader(controller, python, {locations, receiptRef, trace:receivedTrace} = {}) {
  return async ({plan, candidate, receipt}) => {
    const {producer, selector} = plan;
    const adapter = createM2ObservationAdapter({...plan.locations, ...locations, python, developmentRunIds:plan.approved_run_ids});
    // The producer ingests the report. The read-only observer may need another poll.
    const trace = receivedTrace ?? await adapter.readTrace(producer.run_id);
    const request = trace.requests.find(row => row.request_id === receipt.job_id);
    if (!trace.finished || !request?.report?.artifact) return {status:'awaiting_report', reason:'Waiting for the finished Factory run and ingested report'};
    if (request.report_status !== 'valid' || request.report.artifact.sha256 !== receipt.report_sha256 ||
        request.package_id !== producer.package_id || request.package?.sha256 !== producer.package_sha256 ||
        request.admitted_release_digest !== producer.release_digest) {
      return {status:'invalid_report', reason:'Factory report differs from the reserved package, release or Lab receipt'};
    }
    const rows = request.report.results.filter(row => row.metric === producer.metric && row.test_id === selector.test_id &&
      row.arm === selector.arm && (row.request ?? null) === selector.request);
    if (rows.length !== 1) return {status:'invalid_report', reason:'Expected one result matching the frozen test, metric, arm and request'};
    const pair = {target_ref:plan.target.target_ref, baseline:plan.baseline, measurement:{...selector,
      run_id:producer.run_id, request_id:receipt.job_id, report_sha256:receipt.report_sha256, report_pointer:rows[0].report_pointer}};
    const proof = await reproductionRef(controller, adapter, candidate, {...plan.target, reproduction:pair},
      {inputsRef:plan.inputs_ref, guards:producer.guards, receiptRef});
    if (!proof.ref) {
      const retryable = receiptRef ? isRetryableReportEvidenceGap(proof.gap) : /observer receipt/i.test(proof.gap);
      return {status:retryable ? 'awaiting_report' : 'invalid_report', reason:proof.gap};
    }
    return {reproductionRef:proof.ref};
  };
}

/** Resolve only an already reserved key against the received Factory trace. */
export async function resumeReproductionReport({controller, key, locations, python, report, trace}) {
  const selected = report.packet;
  const request = trace.requests.find(row => row.request_id === selected.request_id);
  const operation = controller.refresh().operations[key];
  const result = (status, reason) => ({key, status, reason});
  if (!operation || operation.operation !== 'submit_lab_experiment' || !operation.request.args?.plan_ref) {
    return result('rejected', 'No reserved Factory reproduction owns this report');
  }
  const {producer} = controller.store.resolve(operation.request.args.plan_ref).payload.content;
  if (selected.source_home !== producer.origin_home || selected.run_id !== producer.run_id ||
      selected.task_id !== producer.task_id || trace.task_id !== producer.task_id ||
      selected.request_id !== labRequestId(producer.task_id, producer.package_id, key) ||
      (operation.receipt?.job_id && operation.receipt.job_id !== selected.request_id) ||
      (operation.request.args.expected_job_id && operation.request.args.expected_job_id !== selected.request_id) ||
      (operation.receipt?.report_sha256 && operation.receipt.report_sha256 !== selected.artifact.sha256) ||
      request?.rsi_reproduction !== true || request?.package_id !== producer.package_id ||
      request?.package?.sha256 !== producer.package_sha256 || request?.contract_sha256 !== producer.contract_sha256 ||
      request?.admitted_release_digest !== producer.release_digest || request?.report_status !== 'valid' ||
      request?.report?.artifact?.sha256 !== selected.artifact.sha256 ||
      request?.report?.observation_id !== selected.observation_id) {
    return result('rejected', 'Factory report differs from the reserved reproduction, package, release or native receipt');
  }
  if (!trace.finished) return result('awaiting_report', 'Waiting for the Factory reproduction run to finish');
  return pollReproduction({controller, key, reportReader:reportReader(controller, python,
    {locations:{...locations, originHome:locations.originHome ?? null}, receiptRef:report.ref, trace}), bridge:{
    async lookup(intent) {
      // The independently read native Factory trace is the outcome authority.
      // This lookup has no path to submission or to the native producer.
      return {idempotency_key:intent.key, state:'found', receipt:{
        ...intent.request, adapter_version:intent.adapter_version, arguments_used:intent.request,
        status:'completed', job_id:request.request_id, lab_state:'reported', report_sha256:request.report.artifact.sha256,
      }};
    },
  }});
}

async function sessionPins(controller, config, mapRef, candidate, producer) {
  const manifest = JSON.parse(await readFile(manifestFile, 'utf8'));
  const policyRef = artifact(controller,'policy',manifest);
  const adapterRef = artifact(controller,'adapter',{version:'m2-lab-reproduction/1', endpoint_sha256:producer.endpoint_sha256});
  const skills = controller.activeSkills(await loadSkills({version:config.skillRelease ?? '1'}));
  const improverRefs = skills.map(skill => artifact(controller,'rsi_skill',skill));
  return {targetRef:candidate.target_ref, profileRef:candidate.profile_ref, mapRef, policyRef, adapterRef, improverRefs};
}

async function prepare({controller, config, mapRef, review, locations, python, call}) {
  const spec = review.lab_reproduction;
  if (!spec || !mapRef || !Array.isArray(review.mapping?.measurements)) throw new Error('Publish a Factory map and supply a reviewed lab_reproduction');
  if (!spec.source || !['run_id','request_id','report_pointer'].every(k => typeof spec.source[k] === 'string')) {
    throw new Error('lab_reproduction.source must select one reviewed measurement');
  }
  const sourcePair = review.mapping.measurements.find(pair => same(selectorOf(pair.measurement), spec.source));
  if (!sourcePair) throw new Error('Source is outside the reviewed measurement mapping');
  const selected = sourcePair.measurement;
  if (!spec.hardware_ref || !spec.environment_ref || !same(spec.hardware_ref,selected.hardware_ref) ||
      !same(spec.environment_ref,selected.environment_ref)) {
    throw new Error('Pin the independent destination to the same reviewed hardware and environment as the source');
  }
  if (!(review.diagnosis_cost?.spark_time_h > 0)) throw new Error('Reserve Spark time for the reproduction');
  const reviewedTarget = review.targets.find(entry => same(entry.target_ref,sourcePair.target_ref));
  if (!reviewedTarget || reviewedTarget.reproduction != null) throw new Error('Select a reviewed target awaiting independent reproduction');
  if (!review.development_run_ids.includes(spec.run_id) || spec.run_id === sourcePair.baseline.run_id ||
      review.mapping.measurements.some(pair => pair.measurement.run_id === spec.run_id)) {
    throw new Error('Reproduction requires its own operator-approved development run');
  }
  if (!hash(spec.package_sha256) || !hash(spec.release_digest) || !/^labpkg-[0-9a-f]{32}$/.test(spec.package_id) ||
      typeof spec.task_id !== 'string' || !spec.task_id || !(Date.parse(spec.deadline) > controller.now())) {
    throw new Error('Pin the reproduction task, sealed package, release and future deadline');
  }
  const state = controller.status();
  if (['blocked','stale'].includes(state.readiness.submit_lab_experiment?.status)) throw new Error('Submit capability is blocked or stale; refresh the Factory map');
  const target = await prepareAssessmentTarget({controller,config,target:reviewedTarget});
  const scopedReview = {...review, targets:[reviewedTarget], mapping:{...review.mapping,
    measurements:review.mapping.measurements.filter(pair => same(pair.target_ref,target.target_ref))}};
  const observed = await assessOpportunities({controller,config,mapRef,review:scopedReview,...locations,python});
  if (!observed.assessments.length) throw new Error(observed.reason || 'No recurring approved candidate');
  const adapter = createM2ObservationAdapter({...locations,python,developmentRunIds:review.development_run_ids,measurementMapping:review.mapping});
  const source = await adapter.readComparison(sourcePair);
  const local = localSignal(controller,source.run,source.signal,target);
  const key = comparisonKey(local,{...source.run,environment_ref:local.environment_ref});
  const entry = observed.assessments.find(a => controller.store.resolve(a.assessment_ref).payload.content.key === key);
  if (!entry || entry.status !== 'candidate' || entry.opening.recurrence.status !== 'passed' ||
      entry.opening.budget.status !== 'passed' || entry.opening.reproduction.status !== 'unavailable') {
    throw new Error('The reviewed candidate must need an independent reproduction and have available budget');
  }
  const candidate = controller.store.resolve(entry.assessment_ref).payload.content;
  if (!candidate.runs.includes(source.run.id)) throw new Error('Source must belong to the selected recurrence evidence');
  const writer = namespaceChild(locations.factoryHome,spec.scheduler_home);
  if (await realpath(writer) !== writer) throw new Error('The reproduction writer must be a real Factory home');
  const origin = namespaceChild(locations.originHome ?? locations.factoryHome,spec.scheduler_home);
  if (digest(origin + '\0' + spec.task_id).slice(0,24) !== spec.run_id) throw new Error('Factory home and task differ from the approved run ID');
  const guards = normalizeGuards(spec.guards).map(g => ({...g, arm:selected.arm, request:selected.request ?? null}));
  const producer = {factory_home:writer, origin_home:origin, state_directory:path.join(controller.store.directory,'lab-producer'),
    run_id:spec.run_id, source_run_id:selected.run_id,
    task_id:spec.task_id, package_id:spec.package_id, package_sha256:spec.package_sha256, release_digest:spec.release_digest,
    contract_sha256:selected.contract_sha256, arm:selected.arm, request:selected.request ?? null, test_id:selected.test_id,
    metric:source.signal.metric.quantity, mandatory_checks:target.mandatory_checks, guards,
    spark_time_h:review.diagnosis_cost.spark_time_h};
  const verified = await call({...producer, operation:'verify', idem_key:'preflight'});
  const sourceTrace = await adapter.readTrace(selected.run_id);
  const parent = sourceTrace.requests.find(row => row.request_id === selected.request_id).arms[selected.arm];
  const subjectMatches = ['kind','identity','execution_options_sha256','release_launch_sha256'].every(field =>
    same(parent[field] ?? null,verified.subject?.[field] ?? null));
  if (verified.state !== 'verified' || !hash(verified.endpoint_sha256) || !subjectMatches ||
      verified.run_id !== producer.run_id || verified.package_id !== producer.package_id ||
      verified.task_id !== producer.task_id || verified.package?.sha256 !== producer.package_sha256 ||
      verified.pack_sha256 !== source.signal.metric.conditions.admitted_pack_sha256 ||
      verified.workload_sha256 !== source.signal.metric.conditions.admitted_workload_sha256) {
    throw new Error('Factory producer could not verify the frozen parent and destination package');
  }
  producer.endpoint_sha256 = verified.endpoint_sha256;
  const session = await sessionPins(controller,config,mapRef,candidate,producer);
  const readiness = {map_ref:mapRef, adapter_ref:session.adapterRef, environment_ref:candidate.environment_ref};
  controller.setReadiness('submit_lab_experiment','verified',readiness);
  const inputs = artifact(controller,'m2_approved_development_inputs',{workload:source.signal.metric.conditions.workload,
    request:selected.request ?? null,run_id:spec.run_id},[entry.assessment_ref]);
  const {report_pointer, report_sha256, request_id, run_id, ...selector} = selected;
  selector.request = selected.request ?? null;
  const plan = {review_sha256:digest(review), candidate_ref:entry.assessment_ref, budget_ref:controller.status().budgetRef,
    parent_ref:session.targetRef, profile_ref:session.profileRef, environment_ref:candidate.environment_ref, inputs_ref:inputs,
    approved_run_ids:review.development_run_ids, locations, producer, target, source:spec.source, selector, baseline:sourcePair.baseline,
    diagnosis_cost:review.diagnosis_cost, session_cost:review.session_cost, deadline:spec.deadline};
  const pins = [entry.assessment_ref, plan.budget_ref, session.targetRef, session.profileRef, candidate.environment_ref, inputs];
  const planRef = artifact(controller,'m2_reproduction_plan',plan,pins);
  return {candidateRef:entry.assessment_ref,planRef,plan,session};
}

export async function runReproductionHost({controller,config,mapRef,review,key,factoryHome,originHome,observerWorkspace,
  python,once=false,pollMs=15_000,signal,call=nativeProducer(python)}) {
  if (!Number.isSafeInteger(pollMs) || pollMs < 10 || pollMs > 2147483647) throw new Error('Invalid reproduction poll interval');
  const jobs = listReproductions(controller);
  const content = entry => controller.store.resolve(entry.plan_ref).payload.content;
  let job;
  if (key) {
    job = jobs.find(j => j.key === key);
    if (!job || review) throw new Error('Select one existing --key or supply an initial --review');
  } else if (review) job = jobs.find(j => content(j).review_sha256 === digest(review));
  else {
    if (jobs.length !== 1) throw new Error('Supply a review for a new reproduction or choose an existing --key from status');
    [job] = jobs;
  }
  const reader = reportReader(controller,python);
  let plan;
  if (!job) {
    if (!factoryHome || !observerWorkspace) throw new Error('New reproduction requires --home and --observer-workspace');
    const locations = {factoryHome:await realpath(factoryHome),observerWorkspace:await realpath(observerWorkspace),
      ...(originHome ? {originHome} : {})};
    const prepared = await prepare({controller,config,mapRef,review,locations,python,call});
    plan = prepared.plan;
    job = await submitReproduction({controller,...prepared,bridge:producerBridge(call,plan.producer),reportReader:reader});
  } else {
    plan = content(job);
    job = await pollReproduction({controller,key:job.key,bridge:producerBridge(call,plan.producer),reportReader:reader});
  }
  while (!once && !terminal.has(job.status) && !signal?.aborted) {
    try { await sleep(pollMs,undefined,{signal}); } catch (error) { if (error.name === 'AbortError') break; throw error; }
    job = await pollReproduction({controller,key:job.key,bridge:producerBridge(call,plan.producer),reportReader:reader});
  }
  return job;
}
