import { canonicalJSON, digest } from '../../rsi/records/index.js';

export const ttftMappingSchema = 'software-factory-rsi/m2-ttft-mapping/1';
const boundary = 'client_send_to_first_streamed_token';
const quantity = 'client_ttft_ms';
const referenceFields = ['hardware_ref', 'environment_ref', 'workload_ref', 'protocol_ref', 'model_ref'];
const sha256 = /^[a-f0-9]{64}$/;
const requestId = /^labreq-[a-f0-9]{24}$/;
const pointer = /^\/body\/results\/(0|[1-9][0-9]*)$/;
const named = value => typeof value === 'string' && value.trim().length > 0;
const object = value => value && typeof value === 'object' && !Array.isArray(value);
const equal = (left, right) => canonicalJSON(left) === canonicalJSON(right);
const reference = value => object(value) && Object.keys(value).length === 2 &&
  named(value.id) && typeof value.sha256 === 'string' && sha256.test(value.sha256);

function require(condition, reason) {
  if (!condition) throw new Error(reason);
}

export function validateComparison(pair, developmentRunIds) {
  require(object(pair) && reference(pair.target_ref), 'A reviewed comparison requires an immutable target reference');
  for (const key of ['measurement', 'baseline']) {
    const cell = pair[key];
    require(object(cell) && developmentRunIds.has(cell.run_id),
      `TTFT ${key} is outside the configured development scope`);
    require(requestId.test(cell.request_id) && pointer.test(cell.report_pointer) &&
      sha256.test(cell.report_sha256) && sha256.test(cell.contract_sha256),
      `TTFT ${key} requires report and contract identities and a result pointer`);
    require([cell.test_id, cell.request, cell.arm, cell.lab?.name, cell.lab?.kind].every(named),
      `TTFT ${key} requires the recorded test, request, arm and Lab`);
    require(referenceFields.every(field => reference(cell[field])) &&
      cell.boundary === boundary && cell.aggregation === 'median' && cell.profiler_attached === false,
      `TTFT ${key} requires independent hardware, environment, workload, protocol and model pins and unprofiled client median semantics`);
  }
  const { measurement, baseline } = pair;
  require(!['run_id', 'request_id', 'report_sha256', 'report_pointer'].every(field => measurement[field] === baseline[field]),
    'TTFT measurement and baseline must be distinct report cells');
}

export function indexTTFTMapping(mapping, scope) {
  require(mapping?.schema === ttftMappingSchema && Array.isArray(mapping.measurements),
    'Expected a reviewed M2 TTFT measurement mapping');
  const byRun = new Map();
  const seen = new Set();
  for (const pair of structuredClone(mapping.measurements)) {
    validateComparison(pair, scope);
    const { run_id, request_id, report_pointer } = pair.measurement;
    const key = JSON.stringify([run_id, request_id, report_pointer]);
    require(!seen.has(key), 'Multiple TTFT mappings select the same report cell');
    seen.add(key);
    if (!byRun.has(run_id)) byRun.set(run_id, []);
    byRun.get(run_id).push(pair);
  }
  return byRun;
}

function artifactRef(artifact, selected) {
  return {
    id: `m2-run/${selected.run_id}/${artifact.artifact_id}`,
    sha256: artifact.sha256,
    location: artifact.location,
  };
}

function projectCell(selected, { trace, discovered }, observer) {
  require(trace.finished, 'TTFT requires a finished Factory run');
  const request = trace.requests.find(item => item.request_id === selected.request_id);
  require(request?.report_status === 'valid', 'TTFT requires a valid ingested Lab report');
  const report = request.report;
  const artifact = report.artifact;
  require(artifact.verification === 'sha256' && artifact.sha256 === selected.report_sha256,
    'TTFT report digest differs from the reviewed mapping');
  const receipt = observer.report(selected.run_id, selected.request_id, selected.report_sha256);
  require(receipt, 'No matching PR04 observer receipt for the TTFT report');
  const refs = [
    ['run_id', trace.run_id], ['task_id', trace.task_id], ['source_home', discovered.source_home],
    ['request_id', request.request_id], ['observation_id', report.observation_id],
    ['package_id', request.package_id], ['lab_task_id', request.lab_task_id],
    ['contract_id', request.contract_id], ['contract_sha256', request.contract_sha256],
    ['release_digest', request.release_digest], ['admitted_release_digest', request.admitted_release_digest],
    ['report_status', request.report_status], ['outcome', report.outcome],
    ['result_count', report.results.length],
  ];
  const { packet } = receipt;
  require(packet.schema === 'software-factory-rsi/observed-report/1' &&
    refs.every(([field, value]) => packet[field] === value) &&
    ['artifact_id', 'sha256', 'location', 'size', 'verification'].every(field => packet.artifact?.[field] === artifact[field]) &&
    equal(packet.result_pointers, report.results.slice(0, 64).map(cell => cell.report_pointer)),
    'PR04 observer receipt differs from the PR2 trace');
  require(selected.contract_sha256 === request.contract_sha256 && equal(selected.lab, report.lab),
    'TTFT contract or Lab differs from the reviewed mapping');
  require(['completed', 'partial', 'failed'].includes(report.outcome), 'TTFT Lab report outcome is unavailable');
  const result = report.results.find(cell => cell.report_pointer === selected.report_pointer);
  require(result?.metric === quantity && result.unit === 'ms' &&
    ['test_id', 'request', 'arm'].every(field => result[field] === selected[field]),
    'TTFT result does not match the mapped quantity, unit, test, request or arm');
  const sourceArm = request.arms[result.arm];
  require(sourceArm && object(sourceArm.identity), 'TTFT lacks a sealed subject for the result arm');
  const identity = sourceArm.identity;
  const build = report.builds?.[sourceArm.subject];
  const immutable = value => typeof value === 'string' && /^(?:(?:sha256:)?[a-f0-9]{64}|[a-f0-9]{40})$/.test(value);
  const pinnedIdentity = Object.fromEntries(['executable_sha256', 'image_digest', 'id',
    'sha256', 'commit', 'git_commit', 'revision', 'head_tree']
    .filter(field => immutable(identity[field])).map(field => [field, identity[field]]));
  require(Object.keys(pinnedIdentity).length || immutable(build?.executable_sha256) || immutable(build?.image_id),
    'TTFT result arm lacks an immutable executable, image or source identity');
  if (build) require([
    ['head_tree', 'head_tree'], ['executable_sha256', 'executable_sha256'], ['image_id', 'image_digest'],
  ].every(([buildField, identityField]) => !build[buildField] || !identity[identityField] ||
    build[buildField] === identity[identityField]), 'TTFT Lab build differs from the sealed arm source');
  const execution = {
    kind: sourceArm.kind, identity: pinnedIdentity, options_sha256: sourceArm.execution_options_sha256,
    release_launch_sha256: sourceArm.release_launch_sha256, ...(build ? { build } : {}),
  };
  const parentDigest = digest(execution);
  const parent_ref = { id: `m2-arm/${parentDigest}`, sha256: parentDigest };
  const report_ref = artifactRef(artifact, selected);
  const evidence_ref = { ...report_ref, id: report_ref.id + selected.report_pointer, pointer: selected.report_pointer };
  const { setup } = report;
  const labProfile = request.lab_profile;
  require(selected.lab_profile == null || selected.lab_profile === labProfile, 'TTFT Lab profile differs from the sealed package');
  const conditions = {
    hardware: selected.hardware_ref, environment: selected.environment_ref, workload: selected.workload_ref,
    protocol: selected.protocol_ref, model: selected.model_ref,
    contract_sha256: request.contract_sha256, lab: report.lab, lab_profile: labProfile,
    workload_request: result.request, profiler_attached: selected.profiler_attached,
    admitted_pack_sha256: report.admitted_pack_sha256 ?? null,
    admitted_workload_sha256: report.admitted_workload_sha256 ?? null,
    report_setup: { profile: setup?.profile ?? null, runner: setup?.runner ?? null, deviations: setup?.deviations ?? [] },
  };
  return {
    result,
    metric: ttftMetric(result, conditions),
    parent_ref,
    evidence_ref,
    report_ref,
    package_ref: artifactRef(request.package, selected),
    release_ref: request.release ? artifactRef(request.release, selected) : null,
    receipt_ref: receipt.ref,
    run_id: trace.run_id,
    task_id: trace.task_id,
    request_id: request.request_id,
    report_outcome: report.outcome,
    release_digest: request.admitted_release_digest,
    checks: report.checks.flatMap((check, index) => check.arm === result.arm ? [
      { ...check, evidence_ref: { ...report_ref, id: report_ref.id + `/body/checks/${index}`, pointer: `/body/checks/${index}` } },
    ] : []),
    not_run: report.not_run,
  };
}

function ttftMetric(result, conditions) {
  const samples = result.samples ?? [];
  const valid = value => Number.isFinite(value) && value >= 0;
  require(Array.isArray(samples) && samples.every(valid) && (!Object.hasOwn(result, 'samples') || samples.length),
    'TTFT contains invalid measured samples');
  require(!Object.hasOwn(result, 'statistic') || result.statistic === 'median',
    'TTFT source statistic differs from the reviewed median');
  require(!Object.hasOwn(result, 'value') || (result.statistic === 'median' && valid(result.value)),
    'TTFT aggregate has no valid, explicitly reported median');
  require(samples.length || Object.hasOwn(result, 'value'), 'TTFT has no measured median or raw samples');
  const ordered = [...samples].sort((a, b) => a - b);
  const middle = Math.floor(ordered.length / 2);
  const median = ordered.length % 2 ? ordered[middle] : ordered[middle - 1] / 2 + ordered[middle] / 2;
  const value = samples.length ? median : result.value;
  require(!Object.hasOwn(result, 'value') || !samples.length || value === result.value,
    'TTFT reported median differs from the recorded samples');
  return { quantity, unit: 'ms', boundary, aggregation: 'median', direction: 'lower',
    status: 'measured', value, samples, conditions };
}

export function projectTTFTComparison(pair, observedMeasurement, observedBaseline, observer) {
  const measurement = projectCell(pair.measurement, observedMeasurement, observer);
  const baseline = projectCell(pair.baseline, observedBaseline, observer);
  const conditions = measurement.metric.conditions;
  require(equal(conditions, baseline.metric.conditions),
    'TTFT measurement and baseline conditions differ in Spark hardware, environment, workload, model, protocol or Lab');
  const conditionSha = digest(conditions);
  const conditions_ref = { id: `m2-ttft-conditions/${conditionSha}`, sha256: conditionSha };
  const signal = {
    target_ref: pair.target_ref,
    // Immutable report digest and result pointer identify the exact shared baseline.
    baseline_ref: baseline.evidence_ref,
    parent_execution_ref: measurement.parent_ref,
    environment_ref: conditions.environment,
    conditions_ref,
    symptom: 'Client TTFT exceeds the measured baseline',
    metric: measurement.metric,
    baseline: baseline.metric,
    evidence_refs: [measurement, baseline].flatMap(cell =>
      [cell.evidence_ref, cell.package_ref, cell.release_ref, cell.receipt_ref].filter(Boolean)),
  };
  const run = { id: measurement.run_id, task_id: measurement.task_id, status: 'finished', visibility: 'development',
    inputs_approved: true, environment_ref: conditions.environment, signals: [signal], unavailable: [] };
  return { run, signal, measurement, baseline, checks: measurement.checks, not_run: measurement.not_run,
    arm: measurement.result.arm, report_outcome: measurement.report_outcome };
}
