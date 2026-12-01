import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, readFileSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { createM2ObservationAdapter } from './index.js';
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
