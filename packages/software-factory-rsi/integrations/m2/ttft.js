import { canonicalJSON, deepFreeze, digest } from '../../rsi/records/index.js';

export const ttftMappingSchema = 'software-factory-rsi/m2-ttft-mapping/1';
export const metricMappingSchema = 'software-factory-rsi/m2-metric-mapping/1';
const ttft = {
  quantity: 'client_ttft_ms', unit: 'ms', boundary: 'client_send_to_first_streamed_token',
  aggregation: 'median', direction: 'lower',
};
const legacyMetric = { semantics: ttft, label: 'Client TTFT' };
const approvedMetrics = deepFreeze([
  legacyMetric,
  { label: 'Server evaluation latency per token', semantics: {
    quantity: 'decode_ms_per_token', unit: 'ms/token', boundary: 'server_eval_decode',
    aggregation: 'single', direction: 'lower',
  } },
  { label: 'Server decode throughput', semantics: {
    quantity: 'decode_tokens_per_second', unit: 'tokens/s', boundary: 'server_decode_after_first_token',
    aggregation: 'median', direction: 'higher',
  } },
  { label: 'Client streamed decode throughput', semantics: {
    quantity: 'decode', unit: 'tokens/s', boundary: 'client_first_to_last_streamed_token_id',
    aggregation: 'median', direction: 'higher',
  } },
  { label: 'Sampled engine process group peak memory', semantics: {
    quantity: 'sampled_peak_memory_bytes', unit: 'bytes', boundary: 'engine_process_group_during_measurement',
    aggregation: 'single', direction: 'lower',
  } },
]);
export const opportunityMetricPolicyPin = digest(approvedMetrics);
export function isOpportunityMetric({ metric, unit }) {
  return Boolean(opportunityMetric(metric, unit));
}
export const opportunityMetric = (quantity, unit) =>
  approvedMetrics.find(({semantics}) => semantics.quantity === quantity && semantics.unit === unit)?.semantics;
const semanticFields = Object.keys(ttft);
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

function metricFor(pair, schema) {
  const explicit = schema === metricMappingSchema || (schema === undefined &&
    [pair.measurement, pair.baseline].some(cell => ['quantity', 'unit', 'direction'].some(field => Object.hasOwn(cell, field))));
  if (!explicit) return legacyMetric;
  const definitions = [pair.measurement, pair.baseline].map(cell => {
    const definition = approvedMetrics.find(item => item.semantics.quantity === cell.quantity);
    require(definition && semanticFields.every(field => cell[field] === definition.semantics[field]),
      'M2 metric selectors require approved quantity, unit, boundary, aggregation and direction semantics');
    return definition;
  });
  require(definitions[0] === definitions[1], 'M2 measurement and baseline select different metric semantics');
  return definitions[0];
}

export function validateComparison(pair, developmentRunIds, schema) {
  require(object(pair) && reference(pair.target_ref), 'A reviewed comparison requires an immutable target reference');
  for (const key of ['measurement', 'baseline']) {
    require(object(pair[key]) && developmentRunIds.has(pair[key].run_id),
      `M2 ${key} is outside the configured development scope`);
  }
  const definition = metricFor(pair, schema);
  const { semantics } = definition;
  const isTTFT = semantics === ttft;
  const name = isTTFT ? 'TTFT' : semantics.quantity;
  for (const key of ['measurement', 'baseline']) {
    const cell = pair[key];
    require([cell.request_id, cell.report_pointer, cell.report_sha256, cell.contract_sha256].every(value => typeof value === 'string') &&
      requestId.test(cell.request_id) && pointer.test(cell.report_pointer) &&
      sha256.test(cell.report_sha256) && sha256.test(cell.contract_sha256),
      `${name} ${key} requires report and contract identities and a result pointer`);
    require([cell.test_id, cell.arm, cell.lab?.name, cell.lab?.kind].every(named) &&
      (named(cell.request) || (!isTTFT && cell.request === null)),
      `${name} ${key} requires the recorded test, request, arm and Lab`);
    require(referenceFields.every(field => reference(cell[field])) &&
      cell.boundary === semantics.boundary && cell.aggregation === semantics.aggregation && cell.profiler_attached === false,
      `${name} ${key} requires independent hardware, environment, workload, protocol and model pins and ` +
      (isTTFT ? 'unprofiled client median semantics' : 'unprofiled measurement semantics'));
  }
  const { measurement, baseline } = pair;
  require(!['run_id', 'request_id', 'report_sha256', 'report_pointer'].every(field => measurement[field] === baseline[field]),
    `${name} measurement and baseline must be distinct report cells`);
  return definition;
}

export function indexMetricMapping(mapping, scope) {
  require([ttftMappingSchema, metricMappingSchema].includes(mapping?.schema) && Array.isArray(mapping.measurements),
    'Expected a reviewed M2 measurement mapping');
  const byRun = new Map();
  const seen = new Set();
  for (const pair of structuredClone(mapping.measurements)) {
    validateComparison(pair, scope, mapping.schema);
    const { run_id, request_id, report_pointer } = pair.measurement;
    const key = JSON.stringify([run_id, request_id, report_pointer]);
    require(!seen.has(key), 'Multiple M2 mappings select the same report cell');
    seen.add(key);
    if (!byRun.has(run_id)) byRun.set(run_id, []);
    byRun.get(run_id).push(pair);
  }
  return byRun;
}

export function indexTTFTMapping(mapping, scope) {
  require(mapping?.schema === ttftMappingSchema, 'Expected a reviewed M2 TTFT measurement mapping');
  return indexMetricMapping(mapping, scope);
}

function artifactRef(artifact, selected) {
  return {
    id: `m2-run/${selected.run_id}/${artifact.artifact_id}`,
    sha256: artifact.sha256,
    location: artifact.location,
  };
}

function projectCell(selected, { trace, discovered }, observer, semantics) {
  const name = semantics === ttft ? 'TTFT' : semantics.quantity;
  require(trace.finished, `${name} requires a finished Factory run`);
  const request = trace.requests.find(item => item.request_id === selected.request_id);
  require(request?.report_status === 'valid', `${name} requires a valid ingested Lab report`);
  const report = request.report;
  const artifact = report.artifact;
  require(artifact.verification === 'sha256' && artifact.sha256 === selected.report_sha256,
    `${name} report digest differs from the reviewed mapping`);
  const receipt = observer.report(selected.run_id, selected.request_id, selected.report_sha256);
  require(receipt, `No matching PR04 observer receipt for the ${name} report`);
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
    `${name} contract or Lab differs from the reviewed mapping`);
  require(['completed', 'partial', 'failed'].includes(report.outcome), `${name} Lab report outcome is unavailable`);
  const result = report.results.find(cell => cell.report_pointer === selected.report_pointer);
  require(result?.metric === semantics.quantity && result.unit === semantics.unit &&
    ['test_id', 'arm'].every(field => result[field] === selected[field]) && (result.request ?? null) === selected.request,
    `${name} result does not match the mapped quantity, unit, test, request or arm`);
  const sourceArm = request.arms[result.arm];
  require(sourceArm && object(sourceArm.identity), `${name} lacks a sealed subject for the result arm`);
  const identity = sourceArm.identity;
  const build = report.builds?.[sourceArm.subject];
  const immutable = value => typeof value === 'string' && /^(?:(?:sha256:)?[a-f0-9]{64}|[a-f0-9]{40})$/.test(value);
  const pinnedIdentity = Object.fromEntries(['executable_sha256', 'image_digest', 'id',
    'sha256', 'commit', 'git_commit', 'revision', 'head_tree']
    .filter(field => immutable(identity[field])).map(field => [field, identity[field]]));
  require(Object.keys(pinnedIdentity).length || immutable(build?.executable_sha256) || immutable(build?.image_id),
    `${name} result arm lacks an immutable executable, image or source identity`);
  if (build) require([
    ['head_tree', 'head_tree'], ['executable_sha256', 'executable_sha256'], ['image_id', 'image_digest'],
  ].every(([buildField, identityField]) => !build[buildField] || !identity[identityField] ||
    build[buildField] === identity[identityField]), `${name} Lab build differs from the sealed arm source`);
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
  require(selected.lab_profile == null || selected.lab_profile === labProfile, `${name} Lab profile differs from the sealed package`);
  const conditions = {
    hardware: selected.hardware_ref, environment: selected.environment_ref, workload: selected.workload_ref,
    protocol: selected.protocol_ref, model: selected.model_ref,
    contract_sha256: request.contract_sha256, lab: report.lab, lab_profile: labProfile,
    workload_request: result.request ?? null, profiler_attached: selected.profiler_attached,
    admitted_pack_sha256: report.admitted_pack_sha256 ?? null,
    admitted_workload_sha256: report.admitted_workload_sha256 ?? null,
    report_setup: { profile: setup?.profile ?? null, runner: setup?.runner ?? null, deviations: setup?.deviations ?? [] },
  };
  return {
    result,
    metric: measuredMetric(result, semantics, conditions, name),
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

export function measuredMetric(result, semantics, conditions, name) {
  const { aggregation } = semantics;
  const samples = result.samples ?? [];
  const valid = value => Number.isFinite(value) && value >= 0;
  require(Array.isArray(samples) && samples.every(valid) && (!Object.hasOwn(result, 'samples') || samples.length),
    `${name} contains invalid measured samples`);
  require(result.statistic === aggregation || (aggregation === 'median' && !Object.hasOwn(result, 'statistic')),
    `${name} source statistic differs from the reviewed ${aggregation}`);
  // The MiMo runner emits its median alongside raw samples without a statistic label.
  // Verify that redundant value against the samples below.
  const sampledDecode = semantics.quantity === 'decode' && samples.length > 0 && !Object.hasOwn(result, 'statistic');
  require(!Object.hasOwn(result, 'value') || ((result.statistic === aggregation || sampledDecode) && valid(result.value)),
    `${name} aggregate has no valid, explicitly reported ${aggregation} value`);
  require(samples.length || Object.hasOwn(result, 'value'), `${name} has no measured ${aggregation} value or raw samples`);
  require(aggregation !== 'single' || samples.length <= 1, `${name} contains multiple samples for a single observation`);
  const value = samples.length ? median(samples) : result.value;
  require(!Object.hasOwn(result, 'value') || !samples.length || value === result.value,
    `${name} reported ${aggregation} differs from the recorded samples`);
  return { ...semantics, status: 'measured', value, samples, conditions };
}

function median(samples) {
  const ordered = [...samples].sort((a, b) => a - b);
  const middle = Math.floor(ordered.length / 2);
  return ordered.length % 2 ? ordered[middle] : ordered[middle - 1] / 2 + ordered[middle] / 2;
}

export function projectMetricComparison(pair, observedMeasurement, observedBaseline, observer, { semantics, label }, guards = []) {
  const measurement = projectCell(pair.measurement, observedMeasurement, observer, semantics);
  const baseline = projectCell(pair.baseline, observedBaseline, observer, semantics);
  const conditions = measurement.metric.conditions;
  const isTTFT = semantics === ttft;
  require(equal(conditions, baseline.metric.conditions),
    `${isTTFT ? 'TTFT' : semantics.quantity} measurement and baseline conditions differ in Spark hardware, environment, workload, model, protocol or Lab`);
  const conditionSha = digest(isTTFT ? conditions : { semantics, conditions });
  const conditions_ref = { id: `m2-${isTTFT ? 'ttft' : 'metric'}-conditions/${conditionSha}`, sha256: conditionSha };
  const signal = {
    target_ref: pair.target_ref,
    // Immutable report digest and result pointer identify the exact shared baseline.
    baseline_ref: baseline.evidence_ref,
    parent_execution_ref: measurement.parent_ref,
    environment_ref: conditions.environment,
    conditions_ref,
    symptom: `${label} ${semantics.direction === 'higher' ? 'falls below' : 'exceeds'} the measured baseline`,
    metric: measurement.metric,
    baseline: baseline.metric,
    evidence_refs: [measurement, baseline].flatMap(cell =>
      [cell.evidence_ref, cell.package_ref, cell.release_ref, cell.receipt_ref].filter(Boolean)),
  };
  const run = { id: measurement.run_id, task_id: measurement.task_id, status: 'finished', visibility: 'development',
    inputs_approved: true, environment_ref: conditions.environment, signals: [signal], unavailable: [] };
  const report = observedMeasurement.trace.requests.find(item => item.request_id === measurement.request_id).report;
  const guardResults = guards.map(guard => {
    const rows = report.results.filter(row => row.test_id === guard.test_id && row.arm === guard.arm &&
      row.metric === guard.metric && row.unit === guard.unit && (row.request ?? null) === guard.request);
    require(rows.length === 1, 'Missing or ambiguous report guard ' + guard.metric);
    const { value } = measuredMetric(rows[0], guard, conditions, guard.metric);
    return {guard, value, passed:!(value < guard.minimum || value > guard.maximum),
      report_ref:measurement.report_ref, report_pointer:rows[0].report_pointer};
  });
  return { run, signal, measurement, baseline, checks: measurement.checks, not_run: measurement.not_run, guardResults,
    arm: measurement.result.arm, report_outcome: measurement.report_outcome };
}

export function projectTTFTComparison(pair, observedMeasurement, observedBaseline, observer) {
  return projectMetricComparison(pair, observedMeasurement, observedBaseline, observer, legacyMetric);
}
