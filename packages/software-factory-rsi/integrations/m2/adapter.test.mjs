import assert from 'node:assert/strict';
import { createHash } from 'node:crypto';
import { mkdirSync, mkdtempSync, rmSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { dirname, join } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import test from 'node:test';
import { createM2ObservationAdapter } from './index.js';
import { observe } from '../../rsi/workflow/evidence.js';

const digest = s => createHash('sha256').update(s).digest('hex');
function canonical(v) {
  if (Array.isArray(v)) return v.map(canonical);
  if (!v || typeof v !== 'object') return v;
  return Object.fromEntries(Object.keys(v).sort().map(k => [k, canonical(v[k])]));
}

function fixture(t) {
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
  const observed = observe(runs, { opportunity: { min_runs: 2, min_distinct_tasks: 2 } });
  assert.equal(observed.opportunities.length, 0);
  assert.equal(observed.unavailable[0].run, id);
  mkdirSync(join(home, 'sessions'));
  writeFileSync(join(home, 'sessions/task.state.json'), '{"outcome":null}');
  assert.deepEqual(await adapter.readRuns(query), []);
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
