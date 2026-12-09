import { constants } from 'node:fs';
import { lstat, open } from 'node:fs/promises';
import { dirname, join } from 'node:path';
import { artifact, assessOpportunities } from '../integrations/m2/assess.js';
import { createM2ObservationAdapter, isRetryableReportEvidenceGap } from '../integrations/m2/index.js';
import { labRequestId } from '../integrations/m2/lab-producer.js';
import { observerDatabase } from '../integrations/m2/observer.js';
import { withObserverSnapshot } from '../integrations/m2/observer-store.js';
import { resumeReproductionReport } from '../integrations/m2/reproduction-host.js';
import { listReproductions } from '../integrations/m2/reproduction.js';
import { isOpportunityMetric, opportunityMetricPolicyPin } from '../integrations/m2/ttft.js';
import { sameRef } from '../rsi/adapters/index.js';
import { digest } from '../rsi/records/index.js';
import { checkOpportunityBudget } from '../rsi/workflow/evidence.js';
import { compareSealedArms, resolveScope } from './report-comparison.mjs';
import {singleArmMeasurements} from './single-arm.mjs';

const observedSchema = 'software-factory-rsi/observed-report/1';
const reportReviewSchema = 'software-factory-rsi/m2-report-review/1';
const sha256 = /^[a-f0-9]{64}$/;
const maxReviewBytes = 256 * 1024;
const exactCell = (cell, packet) => cell?.run_id === packet.run_id && cell.request_id === packet.request_id &&
  cell.report_sha256 === packet.artifact?.sha256;

function locationsFor(source) {
  return {factoryHome:source.root, originHome:source.origin_root ?? null,
    observerWorkspace:source.observerWorkspace ?? dirname(source.journal), python:source.python ?? process.env.RSI_REPORT_PYTHON};
}

function validReceipt({ref, packet} = {}) {
  return packet?.schema === observedSchema && sha256.test(ref?.sha256 ?? '') &&
    /^[a-f0-9]{24}$/.test(packet.run_id) && /^labreq-[a-f0-9]{24}$/.test(packet.request_id) &&
    packet.artifact?.verification === 'sha256' && sha256.test(packet.artifact.sha256) &&
    ref.id === 'm2-report/' + digest({run_id:packet.run_id, request_id:packet.request_id,
      sha256:packet.artifact.sha256}) && ref.sha256 === digest(packet);
}

function matchingJobs(controller, packet) {
  return listReproductions(controller).filter(job => {
    const {producer} = controller.store.resolve(job.plan_ref).payload.content;
    return labRequestId(producer.task_id, producer.package_id, job.key) === packet.request_id;
  });
}

async function readDefinition(file) {
  let handle;
  try {
    const candidate = await lstat(file);
    if (!candidate.isFile() || candidate.size > maxReviewBytes) {
      return {signature:'unreadable', error:'Report review must be a bounded regular file'};
    }
    handle = await open(file, constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const info = await handle.stat();
    if (!info.isFile() || info.ino !== candidate.ino || info.dev !== candidate.dev || info.size > maxReviewBytes) {
      return {signature:'unreadable', error:'Report review changed while being opened'};
    }
    const bytes = Buffer.allocUnsafe(maxReviewBytes + 1);
    const {bytesRead} = await handle.read(bytes, 0, bytes.length, 0);
    if (bytesRead !== info.size) return {signature:'unreadable', error:'Report review changed while being read'};
    const body = bytes.subarray(0, bytesRead);
    const signature = digest(body);
    let definition;
    try { definition = JSON.parse(body); }
    catch { return {signature, error:'Report review contains invalid JSON'}; }
    return {signature, definition};
  } catch (error) {
    if (error.code === 'ENOENT') return {signature:'missing'};
    if (['ELOOP','EACCES','EPERM'].includes(error.code)) return {signature:'unreadable', error:'Operator report review is unreadable'};
    throw error;
  } finally {
    await handle?.close();
  }
}

function selectReceipt(review, packet) {
  const matching = review.mapping.measurements.filter(pair => exactCell(pair?.measurement, packet));
  const targets = review.targets.filter(row => matching.some(pair => sameRef(row?.target_ref, pair.target_ref)));
  if (!matching.length || matching.some(pair => !targets.some(row => sameRef(row.target_ref, pair.target_ref)))) {
    throw Error('Comparison must select a measurement from the exact incoming run, request and report digest');
  }
  return {...review, targets, mapping:{...review.mapping,
    measurements:review.mapping.measurements.filter(pair => targets.some(row => sameRef(row.target_ref, pair?.target_ref)))}};
}

async function readReview(directory, {ref, packet}, source) {
  let input = await readDefinition(join(directory,'report-reviews',ref.sha256 + '.json'));
  const standing = input.signature === 'missing';
  if (standing && sha256.test(packet.contract_sha256)) {
    input = await readDefinition(join(directory,'comparison-scopes',packet.contract_sha256 + '.json'));
  }
  const {signature, definition} = input;
  if (signature === 'missing' || input.error) return input;
  let review = definition?.review;
  if (review?.schema !== 'software-factory-rsi/m2-opportunity-review/1' || !Array.isArray(review.mapping?.measurements) ||
      !Array.isArray(review.targets) || !Array.isArray(review.development_run_ids)) {
    return {signature,error:'Invalid development comparison scope'};
  }
  if (standing) {
    if (definition.schema !== 'software-factory-rsi/m2-comparison-scope/1' ||
        definition.contract_sha256 !== packet.contract_sha256) return {signature,error:'Comparison scope contract mismatch'};
    if (review.mapping.measurements.some(pair => pair.measurement?.task_ids !== undefined)) {
      if (definition.development_source_root !== (source.origin_root ?? source.root)) {
        return {signature,error:'The comparison scope is bound to a different development source'};
      }
      const journal = join(locationsFor(source).observerWorkspace, observerDatabase);
      const reserved = new Set([...review.targets.flatMap(t => t.reproduction ? [t.reproduction.measurement.run_id,
        t.reproduction.baseline.run_id] : []), ...review.mapping.measurements.map(pair => pair.baseline.run_id)]);
      const measurements = await withObserverSnapshot(journal, observer => review.mapping.measurements.flatMap(pair => {
        const {task_ids, ...selector} = pair.measurement;
        if (task_ids === undefined) return [pair];
        if (!Array.isArray(task_ids) || !task_ids.length || !task_ids.every(id => typeof id === 'string' && id.length) ||
            selector.run_id !== undefined || selector.contract_sha256 !== packet.contract_sha256 || !selector.lab?.name) {
          throw Error('Automatic enrollment requires declared development tasks, contract and Lab identity');
        }
        const ids = new Set(task_ids.flatMap(id => observer.measuredRuns(id, packet.contract_sha256)));
        return [...ids].filter(id => !reserved.has(id)).map(run_id => ({...pair,discovered:true,
          measurement:{...selector,run_id}}));
      }));
      review = {...review, mapping:{...review.mapping,measurements},development_run_ids:[...new Set([
        ...review.development_run_ids,...measurements.filter(pair => pair.discovered).map(pair => pair.measurement.run_id)])]};
    }
    if (!review.mapping.measurements.some(pair => pair.measurement?.run_id === packet.run_id)) return {signature};
    return {signature, review, standing};
  }
  if (definition.schema !== reportReviewSchema || !sameRef(ref, definition.receipt_ref)) {
    return {signature,error:'Operator review must pin the exact incoming observer receipt'};
  }
  try { return {signature,review:selectReceipt(review,packet)}; }
  catch (error) { return {signature,error:error.message}; }
}

function reviewCells(review) {
  const selected = [...review.mapping.measurements, ...review.targets.map(target => target.reproduction).filter(Boolean)];
  return selected.flatMap(pair => [pair.measurement, pair.baseline]).filter(cell =>
    /^[a-f0-9]{24}$/.test(cell?.run_id) && /^labreq-[a-f0-9]{24}$/.test(cell?.request_id) && sha256.test(cell?.report_sha256));
}

/** Pin only the decision inputs that can make a previously recorded gap actionable. */
export async function reportDecisionSignature({controller, config, mapRef, directory, source, report}) {
  if (!validReceipt(report)) return 'invalid';
  const jobs = matchingJobs(controller, report.packet);
  if (jobs.length) return digest(jobs.map(({key, plan_ref}) => ({key, plan_ref})));
  const {signature, review, standing} = await readReview(directory, report, source);
  if (!review) return digest(['sealed-comparison/3', opportunityMetricPolicyPin, signature]);
  const locations = locationsFor(source);
  let evidence = null;
  try {
    evidence = await withObserverSnapshot(join(locations.observerWorkspace, observerDatabase), observer =>
      standing ? review.development_run_ids.map(id => observer.reportIdentities(id)) :
        reviewCells(review).map(cell => observer.report(cell.run_id, cell.request_id, cell.report_sha256)?.ref ?? null));
  } catch (error) {
    if (!isRetryableReportEvidenceGap(error.message)) throw error;
  }
  const state = controller.status();
  const budget = checkOpportunityBudget({state, now:controller.now(), diagnosisCost:review.diagnosis_cost,
    sessionCost:review.session_cost});
  return digest(['sealed-comparison/3', opportunityMetricPolicyPin, signature, mapRef ?? null, config.profile.opportunity, state.readiness.read_runs?.status ?? null,
    state.budgetRef ?? null, budget.status, budget.reason, evidence]);
}

/** Route an already verified observer receipt using only read capabilities on Factory and Lab. */
export async function decideReport({controller, config, mapRef, directory, source, report}) {
  const reply = (status, reason, details) => ({status, reason, ...details});
  if (!validReceipt(report)) return reply('rejected', 'Observer receipt identity differs from the incoming report');
  const {packet} = report;
  if (packet.report_status !== 'valid') return reply('rejected', 'The Factory did not validate this Lab report');
  const jobs = matchingJobs(controller, packet);
  if (jobs.length > 1) return reply('rejected', 'More than one reproduction claims the native request');
  const locations = locationsFor(source);
  const adapter = createM2ObservationAdapter({...locations, developmentRunIds:[packet.run_id]});
  let trace;
  try {
    trace = await adapter.readTrace(packet.run_id);
  } catch (error) {
    return reply(isRetryableReportEvidenceGap(error.message) ? 'waiting_report' : 'needs_evidence', error.message);
  }
  const request = trace.requests.find(row => row.request_id === packet.request_id);
  if (trace.task_id !== packet.task_id || request?.report_status !== 'valid' ||
      request.report.artifact.sha256 !== packet.artifact.sha256 || request.report.observation_id !== packet.observation_id) {
    return reply('rejected', 'Factory trace differs from the incoming observer receipt');
  }
  if (jobs.length) {
    const [{key}] = jobs;
    const result = await resumeReproductionReport({controller, key, locations, python:locations.python, report, trace});
    const details = {reproduction_key:key, result_status:result.status,
      assessment_refs:result.assessment_ref ? [result.assessment_ref] : []};
    if (['running','intent','outcome_unknown','awaiting_report'].includes(result.status)) {
      return reply('waiting_report', result.reason, details);
    }
    return reply(['rejected','invalid_report','failed','cancelled'].includes(result.status) ? 'rejected' : 'resumed',
      result.reason, details);
  }
  if (request.rsi_reproduction) return reply('needs_evidence', 'No matching reserved reproduction is available for this native request');
  if (!request.report.results.some(isOpportunityMetric)) {
    return reply('observed', 'Report has no governed opportunity measurement');
  }
  if (!trace.finished) return reply('waiting_report', 'Waiting for the Factory run to finish');
  const input = await readReview(directory, report, source);
  const {error, standing} = input;
  if (error) return reply('needs_evidence', error);
  let review = input.review;
  const comparison = compareSealedArms(request);
  const comparisonRefs = comparison.comparisons.length ? [artifact(controller,'m2_sealed_arm_comparison',{
    receipt_ref:report.ref, run_id:packet.run_id, request_id:packet.request_id, report_sha256:packet.artifact.sha256,
    package_id:packet.package_id, contract_sha256:request.contract_sha256, admitted_release_digest:request.admitted_release_digest,
    arm_identities:Object.fromEntries(Object.entries(request.arms).map(([arm,subject])=>[arm,subject.identity])),
    lab:request.report.lab, model_pack_sha256:request.report.admitted_pack_sha256 ?? null,
    workload_sha256:request.report.admitted_workload_sha256 ?? null, comparisons:comparison.comparisons,
  })] : [];
  const details = {comparison_refs:comparisonRefs};
  const single=singleArmMeasurements(request);
  if (single.length) details.single_arm=single;
  if (!review) {
    if (!comparisonRefs.length) return reply('needs_evidence',comparison.reason,details);
    return reply('observed',`Compared ${comparison.comparisons.length} paired measurements within this report. Cross-run recurrence and independent reproduction still require comparable evidence.`,details);
  }
  let result;
  try {
    if (standing) {
      const scoped = createM2ObservationAdapter({...locations, developmentRunIds:review.development_run_ids});
      review = selectReceipt(await resolveScope(review,scoped.readTrace),packet);
    }
    result = await assessOpportunities({controller, config, mapRef, review, ...locations, receiptRef:report.ref});
  } catch (error) {
    if (error.code) throw error;
    return reply(isRetryableReportEvidenceGap(error.message) ? 'waiting_report' : 'needs_evidence', error.message,details);
  }
  details.assessment_refs = result.assessments.map(row => row.assessment_ref);
  details.opportunity_refs = result.opportunities;
  const gap = result.unavailable.find(row => isRetryableReportEvidenceGap(row.reason));
  if (gap && !result.opportunities.length) return reply('waiting_report', gap.reason, details);
  if (!result.assessments.length) return reply('needs_evidence', result.unavailable[0]?.reason ?? result.reason, details);
  return reply(result.assessments.every(row => row.decision === 'NEEDS_REVIEW') ? 'needs_evidence' : 'assessed',
    result.unavailable[0]?.reason ?? result.assessments.find(row => row.reason)?.reason ?? null, details);
}
