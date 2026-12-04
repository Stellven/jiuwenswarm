import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readdirSync, readFileSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { createM2ObservationAdapter } from './index.js';
import { ObserverStore } from './observer-store.js';
import { createTTFTFixture } from './test-support/ttft-fixture.mjs';
import { observe } from '../../rsi/workflow/evidence.js';
import { digest as recordDigest } from '../../rsi/records/index.js';

const digest = s => createHash('sha256').update(s).digest('hex');
function canonical(v) {
  if (Array.isArray(v)) return v.map(canonical);
  if (!v || typeof v !== 'object') return v;
  return Object.fromEntries(Object.keys(v).sort().map(k => [k, canonical(v[k])]));
}

function fixture(t, results) {
  const home = mkdtempSync(join(tmpdir(), 'rsi-m2-test-'));
  t.after(() => rmSync(home, { recursive: true, force: true }));
  const db = new DatabaseSync(join(home, 'factory.sqlite'));
  db.exec(`
    CREATE TABLE tasks(task_id);
    CREATE TABLE decisions(task_id, rev, action);
    CREATE TABLE observations(task_id, obs_id, kind, "values", source_artifacts, host_run);
    CREATE TABLE artifacts(task_id, artifact_id, size, sha256, media_type, location, complete);
    CREATE TABLE attempts(task_id, attempt_id, kind, state);
    INSERT INTO tasks VALUES ('task');
    INSERT INTO decisions VALUES ('task', 1, '{"type":"accept"}');
  `);
  function put(id, doc) {
    const bytes = JSON.stringify(canonical(doc)) + '\n';
    const sha = digest(bytes);
    const location = `artifacts/${sha.slice(0, 2)}/${sha}`;
    mkdirSync(dirname(join(home, location)), { recursive: true });
    writeFileSync(join(home, location), bytes);
    db.prepare("INSERT INTO artifacts VALUES ('task',?,?,?,'application/json',?,1)")
      .run(id, Buffer.byteLength(bytes), sha, location);
  }
  const release = { schema: 'factory.release/1' };
  const releaseDigest = digest(JSON.stringify(canonical(release)));
  put('release:' + releaseDigest, release);
  const pkg = { schema: 'factory.lab-package/1', origin: { task_id: 'task' }, subjects: {},
    contract: { id: 'contract', sha256: 'a'.repeat(64) }, lab_task: { lab_task_id: 'lab', arms: {} },
    release: { digest: releaseDigest, document: release } };
  const packageId = 'labpkg-' + digest(JSON.stringify(canonical(pkg))).slice(0, 32);
  put('lab-package:' + packageId, { ...pkg, package_id: packageId });
  const requestId = 'labreq-' + digest(['task', packageId, 'first'].join('\0')).slice(0, 24);
  const request = { request_id: requestId, package_id: packageId, contract: 'contract', lab_task_id: 'lab',
    idem_key: 'first', release_digest: releaseDigest };
  db.prepare("INSERT INTO observations VALUES ('task',?,'lab_request',?,?,'{}')")
    .run(requestId + ':request', JSON.stringify(request), JSON.stringify(['lab-package:' + packageId]));
  if (results) {
    const reportId = requestId + ':report.json';
    const receipt = { decision: 'admitted', request_id: requestId, package_id: packageId,
      release_digest: releaseDigest, contract_sha256: pkg.contract.sha256 };
    const body = { schema: 'factory.lab-report/1', request_id: requestId, package_id: packageId,
      contract: pkg.contract, lab_task_id: 'lab', lab: 'test-lab', outcome: 'partial', admission: receipt,
      results, limits: [], checks: [], not_run: [{ test_id: 'accuracy', reason: 'interrupted' }], files: [] };
    put(reportId, { schema: 'factory.lab-message/1', type: 'report', sender: 'lab', request_id: requestId, body, files: [] });
    const values = { ...body, valid: true, release_digest: releaseDigest };
    db.prepare("INSERT INTO observations VALUES ('task',?,'lab_report',?,?,'{}')")
      .run(requestId + ':report', JSON.stringify(values), JSON.stringify([reportId]));
  }
  db.close();
  const id = digest('/original/factory\0task').slice(0, 24);
  const options = { factoryHome: home, originHome: '/original/factory', developmentRunIds: [id],
    python: process.env.RSI_TEST_PYTHON };
  return { home, id, options, key: { factory_run_id: id, request_id: requestId, release_digest: releaseDigest } };
}

test('scoped readRuns reaches the workflow only for finished Factory runs', async t => {
  const { home, id, options } = fixture(t);
  const adapter = createM2ObservationAdapter(options);
  await assert.rejects(adapter.readTrace('0'.repeat(24)), /outside configured/);
  await assert.rejects(adapter.readRuns({ finished_only: true, visibility: 'heldout' }), /Unsupported/);
  const query = { finished_only: true, visibility: 'development' };
  const runs = await adapter.readRuns(query);
  assert.deepEqual(runs.map(r => r.id), [id]);
  assert.equal(runs[0].trace.requests[0].report_status, 'no_ingested_report');
  await assert.rejects(adapter.lookupMeasurement({ runId: id, requestId: runs[0].trace.requests[0].request_id,
    reportPointer: '/body/results/0' }), /requires a valid ingested report/);
  const observed = observe(runs, { opportunity: { min_runs: 2, min_distinct_tasks: 2 } });
  assert.equal(observed.opportunities.length, 0);
  assert.equal(observed.unavailable[0].run, id);
  mkdirSync(join(home, 'sessions'));
  writeFileSync(join(home, 'sessions/task.state.json'), '{"outcome":null}');
  assert.deepEqual(await adapter.readRuns(query), []);
});

test('a partial M2 report cell retrieves cited corpus findings and preserves an unmatched measurement', async t => {
  const results = [
    { arm: 'C3', test_id: 'timing', request: 'p512', metric: 'client_ttft_ms', unit: 'ms', samples: [2, 3] },
    { arm: 'C3', test_id: 'timing', metric: 'zyxunrecorded', unit: 'ms', value: 0 },
  ];
  const { id, key, home, options } = fixture(t, results);
  const adapter = createM2ObservationAdapter(options);
  const selector = { runId: id, requestId: key.request_id, reportPointer: '/body/results/0' };
  const { measurement, corpus, memory } = await adapter.lookupMeasurement(selector);
  assert.equal(measurement.factory_run_id, id);
  assert.equal(measurement.admitted_release_digest, key.release_digest);
  assert.equal(measurement.outcome, 'partial');
  const bytes = readFileSync(join(home, measurement.report_artifact.location));
  assert.equal(digest(bytes), measurement.report_artifact.sha256);
  assert.deepEqual(JSON.parse(bytes).body.results[0], results[0]);
  assert.deepEqual(measurement.result, { ...results[0], report_pointer: selector.reportPointer });
  assert.deepEqual(memory, []);
  assert.ok(corpus.length > 0 && corpus.length <= 3);
  const sourceManifest = JSON.parse(readFileSync(new URL('../diagnosis/data/runs.json', import.meta.url), 'utf8'));
  const prior = corpus.find(r => r.id === 'run-muse-dual-iq2xxs-155');
  assert.deepEqual(prior.measurements, sourceManifest.records.find(r => r.id === prior.id).measurements);
  assert.deepEqual(prior.source, sourceManifest.sources.find(s => s.id === prior.source_id));
  assert.ok(prior.workload && prior.limitations && prior.locator && prior.source.sha256);
  const unmatched = await adapter.lookupMeasurement({ ...selector, reportPointer: '/body/results/1' });
  assert.deepEqual(unmatched.corpus, []);
  assert.equal(unmatched.measurement.result.value, 0);
  await assert.rejects(adapter.lookupMeasurement({ ...selector, reportPointer: '/body/results/2' }), /pointer is absent/);
  await assert.rejects(adapter.lookupMeasurement({ ...selector, requestId: 'other' }), /request is absent/);
  await assert.rejects(adapter.lookupMeasurement({ ...selector, runId: '0'.repeat(24) }), /outside configured/);
  const unavailable = createM2ObservationAdapter({ ...options, corpusPath: join(home, 'missing.sqlite') });
  await assert.rejects(unavailable.lookupMeasurement(selector), /unable to open database/);
});

test('journal lookup returns cited public evidence from a different development run', async t => {
  const { id, key, options } = fixture(t, [{ metric: 'decode_ms_per_token', arm: 'A', unit: 'ms/token', value: 5 }]);
  const prior = 'b'.repeat(24);
  const records = new Map();
  const entries = [];
  for (const [label, run, visibility, type] of [
    ['prior', prior, 'development', 'public_change_context'], ['current', id, 'development', 'public_candidate'],
    ['hidden', prior, 'held_out', 'public_candidate'], ['private', prior, 'development', 'private_review'],
    ['unbound', null, 'development', 'public_candidate'],
  ]) {
    const record = { id: label, kind: 'artifact', visibility, payload: {
      artifact_type: type, content: { factory_run_id: run, observation: 'Decode slowed after warmup' },
    } };
    records.set(label, record);
    entries.push({ id: 'intake/' + label, evidenceRefs: [{ id: label, sha256: recordDigest(record) }], reason: 'decode' });
  }
  const journal = { controller: { readMemoryIntake(role) { assert.equal(role, 'proposer'); return entries; } },
    store: { resolve(ref) { return records.get(ref.id); } } };
  const adapter = createM2ObservationAdapter({ ...options, journal });
  const selector = { runId: id, requestId: key.request_id, reportPointer: '/body/results/0' };
  const { memory } = await adapter.lookupMeasurement(selector);
  assert.deepEqual(memory.map(row => row.evidence_ref), entries[0].evidenceRefs);
  assert.equal(memory[0].source_run_id, prior);
  records.get('prior').payload.content.observation = 'rewritten';
  await assert.rejects(adapter.lookupMeasurement(selector), /identity mismatch/);
});

test('independent Lab records join only on run, release and request, retaining failed trials', async t => {
  const { id, options, key } = fixture(t);
  const row = { ...key, lab_id: 'lab', trial_id: 'trial-7', outcome: 'failed',
    evidence: [{ location: 'lab://trials/7/log', sha256: 'a'.repeat(64) }] };
  let rows = [row];
  const adapter = createM2ObservationAdapter({ ...options, lookupLabTrials: async filter => {
    assert.deepEqual(filter, key);
    return rows;
  } });
  const [request] = (await adapter.readTrace(id)).requests;
  assert.equal(request.lab_trials[0].trial_id, 'trial-7');
  assert.equal(request.lab_trials[0].evidence[0].verification, 'lab_reported');
  assert.equal(request.admitted_release_digest, null);
  for (const field of Object.keys(key)) {
    rows = [{ ...row, [field]: 'wrong' }];
    await assert.rejects(adapter.readTrace(id), /different run, request or release/);
  }
  rows = [row, row];
  await assert.rejects(adapter.readTrace(id), /duplicate/);
  rows = [];
  assert.deepEqual((await adapter.readTrace(id)).requests[0].lab_trials, []);
});

const development = { finished_only: true, visibility: 'development' };

test('reviewed TTFT reaches recurrence from observed root and scheduler report receipts', async t => {
  const options = await createTTFTFixture(t);
  const files = readdirSync(options.observerWorkspace);
  const adapter = createM2ObservationAdapter(options);
  const runs = await adapter.readRuns(development);
  const measured = runs.filter(run => run.signals.length);
  assert.equal(measured.length, 3);
  assert.equal(runs.every(run => !Object.hasOwn(run, 'trace')), true);
  const observed = observe(runs, { opportunity: { min_runs: 3, min_distinct_tasks: 2 } });
  assert.equal(observed.candidates.length, 1);
  assert.deepEqual(observed.candidates[0].tasks, ['task-one', 'task-two']);
  const replay = await adapter.readComparison(options.reproduction);
  assert.equal(replay.signal.metric.value, 20);
  assert.equal(replay.signal.baseline.value, 10);
  assert.equal(replay.measurement.receipt_ref.id.startsWith('m2-report/'), true);
  assert.equal(replay.measurement.result.report_pointer, options.reproduction.measurement.report_pointer);
  assert.equal(replay.checks[0].evidence_ref.pointer, '/body/checks/0');
  assert.equal(replay.arm, 'C3');
  assert.equal(replay.run.inputs_approved, true);
  assert.notEqual(replay.measurement.release_digest,
    measured[0].signals[0].evidence_refs.find(ref => ref.id.includes('/release:')).id.split('release:')[1]);
  assert.deepEqual(replay.signal.baseline_ref, measured[0].signals[0].baseline_ref);
  assert.deepEqual(replay.signal.parent_execution_ref, measured[0].signals[0].parent_execution_ref);
  assert.deepEqual(readdirSync(options.observerWorkspace), files);
});

test('TTFT requires independent matching scope, pins, receipts and source evidence', async t => {
  const options = await createTTFTFixture(t);
  const adapter = createM2ObservationAdapter(options);
  const change = async (field, value, reason) => {
    const pair = structuredClone(options.reproduction);
    pair.baseline[field] = value;
    await assert.rejects(adapter.readComparison(pair), reason);
  };
  const different = { id: 'different', sha256: 'e'.repeat(64) };
  for (const field of ['hardware_ref', 'environment_ref', 'workload_ref', 'protocol_ref', 'model_ref']) {
    await change(field, different, /conditions differ/);
  }
  await change('profiler_attached', true, /unprofiled/);
  await change('aggregation', 'mean', /median/);
  await change('boundary', 'engine-decode-start', /median semantics/);
  await change('run_id', 'f'.repeat(24), /development scope/);
  await change('report_sha256', 'e'.repeat(64), /report digest differs/);
  await change('contract_sha256', 'e'.repeat(64), /contract or Lab differs/);
  await change('lab', { name: 'another-lab', kind: 'operator' }, /contract or Lab differs/);
  await change('request', 'p2048', /result does not match/);
  await change('report_pointer', '/body/results/63', /result does not match/);

  const store = new ObserverStore(join(options.observerWorkspace, 'observer.sqlite'));
  const report = store.report(options.baseline.run_id, options.baseline.request_id, options.baseline.report_sha256);
  store.close();
  const db = new DatabaseSync(join(options.observerWorkspace, 'observer.sqlite'));
  try {
    db.exec('DROP TRIGGER observed_report_delete');
    db.prepare('DELETE FROM reports WHERE id=?').run(report.ref.id);
  } finally {
    db.close();
  }
  await assert.rejects(adapter.readComparison(options.reproduction), /No matching PR04 observer receipt/);
  const runs = await adapter.readRuns(development);
  assert.ok(runs.every(run => !run.signals.length));
});

test('TTFT admits result pointers beyond the observer preview and keeps check attribution arm-specific', async t => {
  const options = await createTTFTFixture(t, { editReport: body => {
    const selected = body.results[0];
    body.results = Array.from({ length: 66 }, () => ({ ...selected }));
    body.checks = body.checks.filter(check => check.test_id !== 'skipped');
    body.checks.push({ test_id: 'other-check', check: 'shared-output-match', verdict: 'pass' });
    body.not_run = [{ test_id: 'skipped', reason: 'interrupted' }];
    body.outcome = 'partial';
  } });
  options.reproduction.measurement.report_pointer = '/body/results/65';
  const replay = await createM2ObservationAdapter(options).readComparison(options.reproduction);
  assert.equal(replay.report_outcome, 'partial');
  assert.equal(replay.measurement.evidence_ref.pointer, '/body/results/65');
  assert.deepEqual(replay.checks.map(check => check.check), ['output-match']);
  assert.deepEqual(replay.not_run, [{ test_id: 'skipped', reason: 'interrupted' }]);
});

test('TTFT accepts a relocated root only with the identity pinned by the observer', async t => {
  const options = await createTTFTFixture(t, { originHome: null });
  const factoryHome = join(options.directory, 'relocated-factory');
  renameSync(options.factoryHome, factoryHome);
  for (const originHome of [null, factoryHome]) {
    const mismatched = createM2ObservationAdapter({ ...options, factoryHome, originHome });
    await assert.rejects(mismatched.readComparison(options.reproduction), /another Factory root or origin/);
  }
  const relocated = createM2ObservationAdapter({ ...options, factoryHome, originHome: options.factoryHome });
  assert.equal((await relocated.readComparison(options.reproduction)).signal.metric.value, 20);
  assert.equal((await relocated.readRuns(development)).filter(run => run.signals.length).length, 3);
});

const decodeThroughput = {
  quantity: 'decode_tokens_per_second', unit: 'tokens/s', boundary: 'server_decode_after_first_token',
  aggregation: 'median', direction: 'higher',
};
const decodeLatency = {
  quantity: 'decode_ms_per_token', unit: 'ms/token', boundary: 'server_eval_decode',
  aggregation: 'single', direction: 'lower',
};
const clientDecode = { ...decodeThroughput, quantity: 'decode', boundary: 'client_first_to_last_streamed_token_id' };
const sampledPeakMemory = {
  quantity: 'sampled_peak_memory_bytes', unit: 'bytes', boundary: 'engine_process_group_during_measurement',
  aggregation: 'single', direction: 'lower',
};

for (const metric of [decodeThroughput, clientDecode, decodeLatency, sampledPeakMemory]) {
  test(`reviewed ${metric.quantity} uses the frozen reported statistic and measurement boundary`, async t => {
    const options = await createTTFTFixture(t, { metric });
    const adapter = createM2ObservationAdapter(options);
    const replay = await adapter.readComparison(options.reproduction);
    for (const [field, value] of Object.entries(metric)) assert.equal(replay.signal.metric[field], value);
    assert.equal(replay.signal.metric.value, metric.direction === 'higher' ? 10 : 20);
    assert.notEqual(replay.signal.metric.value, replay.signal.baseline.value);
    if (metric.aggregation === 'single') {
      assert.equal(replay.measurement.result.statistic, 'single');
      assert.equal(replay.measurement.metric.conditions.workload_request, null);
    }
    const runs = await adapter.readRuns(development);
    const profile = { opportunity: { min_runs: 3, min_distinct_tasks: 2 } };
    assert.equal(observe(runs, profile).candidates.length, 1);

    for (const [field, value] of Object.entries({
      unit: 'incorrect unit', boundary: 'other_window', aggregation: 'mean', direction: 'sideways',
    })) {
      const pair = structuredClone(options.reproduction);
      pair.measurement[field] = value;
      await assert.rejects(adapter.readComparison(pair), /approved.*semantics/i);
    }
    const pair = structuredClone(options.reproduction);
    Object.assign(pair.measurement, metric === decodeThroughput ? decodeLatency : decodeThroughput);
    await assert.rejects(adapter.readComparison(pair), /different metric semantics/i);
    pair.measurement = structuredClone(options.reproduction.measurement);
    pair.measurement.protocol_ref = { id: 'different-window', sha256: 'f'.repeat(64) };
    await assert.rejects(adapter.readComparison(pair), /conditions differ/i);
  });
}

test('client decode rejects an unlabelled aggregate that differs from its raw median', async t => {
  const options = await createTTFTFixture(t, { metric: clientDecode, editReport: body => {
    body.results[0].value = 999;
  } });
  await assert.rejects(createM2ObservationAdapter(options).readComparison(options.reproduction), /differs from the recorded samples/);
});

test('decode requires an actual matching source statistic and usable samples', async t => {
  const options = await createTTFTFixture(t, { metric: decodeLatency, editReport: body => {
    body.results[0].statistic = 'median';
  } });
  const adapter = createM2ObservationAdapter(options);
  await assert.rejects(adapter.readComparison(options.reproduction), /source statistic differs/i);
  assert.ok((await adapter.readRuns(development)).every(run => !run.signals.length));
});

test('a native RSI reproduction cannot become recurrence evidence or a baseline', async t => {
  const options = await createTTFTFixture(t, { reproductionKey: 'm2-reproduction/' + 'a'.repeat(64) });
  const { reproduction } = options;
  const { measurements } = options.measurementMapping;
  const withTaggedBaseline = { ...measurements[0], baseline: reproduction.measurement };
  measurements.splice(0, 1, withTaggedBaseline);
  measurements.push(reproduction);

  const adapter = createM2ObservationAdapter(options);
  const taggedRunId = reproduction.measurement.run_id;
  const trace = await adapter.readTrace(taggedRunId);
  assert.equal(trace.requests[0].rsi_reproduction, true);
  const runs = await adapter.readRuns(development);
  assert.match(runs.find(run => run.id === taggedRunId).unavailable[0], /RSI reproduction.*recurrence/);
  assert.match(runs.find(run => run.id === withTaggedBaseline.measurement.run_id).unavailable[0], /RSI reproduction.*baseline/);
  assert.equal(runs.filter(run => run.signals.length).length, 2);
  const profile = { opportunity: { min_runs: 3, min_distinct_tasks: 2 } };
  assert.equal(observe(runs, profile).candidates.length, 0);
  assert.equal((await adapter.readComparison(reproduction)).measurement.run_id, taggedRunId);
  await assert.rejects(adapter.readComparison(withTaggedBaseline), /RSI reproduction.*baseline/);
});
