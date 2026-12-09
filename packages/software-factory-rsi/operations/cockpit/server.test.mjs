import assert from 'node:assert/strict';
import { once } from 'node:events';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { get } from 'node:http';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import { test } from 'node:test';
import { createCockpitServer } from './server.mjs';
import { projectStatus } from './status.mjs';
import { main as rsi } from '../../rsi/cli/index.js';

const token = 'a'.repeat(64);
const approval = 'b'.repeat(64);
const evidence = 'e'.repeat(64);
const privateValue = 'PRIVATE-PROBE';
const handoffStatuses = ['waiting_report', 'rejected', 'needs_evidence', 'assessed', 'resumed', 'observed'];

async function fixture(t, operatorToken) {
  const stateDir = await mkdtemp(join(tmpdir(), 'rsi-cockpit-'));
  t.after(() => rm(stateDir, { recursive: true, force: true }));
  const view = join(stateDir, 'view');
  const worker = join(stateDir, 'orchestrator');
  const triage = join(stateDir, 'triage');
  await Promise.all([mkdir(view), mkdir(worker), mkdir(triage)]);
  const at = new Date().toISOString();
  const write = (file, object) => writeFile(file, JSON.stringify(object));
  const controlScript = join(stateDir, 'test-control.mjs');
  await Promise.all([
    write(join(view, 'status.json'), {
      at, host: privateValue,
      local_observer: {at, checked:at, status:'unchanged', advice:{signal:'watch',summary:'Watch ' + privateValue}},
      controller: {
        budgetReady: true, allowance: null, level: 'A0',
        spent: { tokens: 3, model_calls: 1 }, workers: [{ role: 'run', pid: 85192 }, { role: privateValue }],
      },
      observers: [{
        running: true, root: privateValue, runs: [{ id: 'run-fixture', task: 'Fixture task', discovered: at }],
        last_report: { run: 'run-fixture', request: 'lab-fixture', sha256: approval, record_sha256: evidence },
      }],
      studios: [{ active: true, listener: privateValue, matched: 1, runs: [privateValue] }],
      failed_runs: [{ run: 'run-fixture', task: 'Fixture task', studio: privateValue, state: 'failed',
        at, observed: true, summary: 'Fixture warmup failed.', record: evidence }],
      resources: { cpu: 1.5, cpu_limit: 14, memory: 1024, memory_limit: 2048 },
      gpu: { devices: [{ index: 2, name: privateValue, utilization: 38, used_mib: 512, total_mib: 2048 }] },
    }),
    write(join(triage, 'context.json'), {published:at, candidates:[], requested:0, guidance:privateValue}),
    write(join(view, 'map.json'), { created: at, factory: privateValue, findings: 4,
      scope:{included_paths:[privateValue]}, gaps:[{scope:privateValue, reason:'Outside scope'}],
      readiness:[{operation:'read_runs',level:'A1',status:'unavailable',reason:'No adapter verified'}],
      files: [{ path: privateValue, sha256: evidence }] }),
    write(join(worker, 'status.json'), {
      at, mode: 'Manual', modeVersion: 'initial', start: 'private-start-id', state: 'Waiting: ' + privateValue,
      pending: {
        message: 'Check model latency. ' + privateValue + ' token=fixture-secret at 192.0.2.12.',
        key: 'request-id', approval, kind: 'diagnosis', runId: 'run-fixture', measured: 90, baseline: 60, unit: 'ms', quantity: 'ttft',
        evidence: [{ sha256: evidence, payload: privateValue }, { sha256: privateValue }],
      },
      logs: [{ at, type: 'start', message: privateValue }, { type: privateValue, message: privateValue },
        { at, type: 'cc_lookup', message: 'Awaiting evidence for startup_probe.', run_id:'run-fixture', ref:{sha256:evidence} },
        { at, type: 'fix_decision', message: 'Operator rejected the proposed fix.' }],
      reportHandoff: {
        total: 12, counts: Object.fromEntries(handoffStatuses.map(state => [state, 2])),
        error: 'Report scan interrupted at 192.0.2.13.',
        items: [...handoffStatuses.map(state => ({
          status: state, run_id: 'run-fixture', request_id: 'handoff-' + state, release_digest: approval,
          report_sha256: state === 'waiting_report' ? null : evidence,
          reason: state === 'rejected' ? 'Receipt mismatch at 192.0.2.14.' : state === 'needs_evidence' ? 'Baseline missing.' : null,
          task_id: 'task-private', package_id: 'package-private', receipt_id: state === 'waiting_report' ? null : 'receipt-private',
          ...(state === 'resumed' && { reproduction_key: 'reproduction-fixture',
            assessment_refs: [{ id: 'assessment-fixture', sha256: evidence, path: 'do-not-project' }, 'assessment-secondary'],
            opportunity_refs: [{ id: 'opportunity-fixture', sha256: approval }],
            receipt_sha256: evidence, source_id: 'source-fixture' }),
        })), { status: 'unknown', reason: 'do-not-project' }],
      },
    }),
    writeFile(controlScript, `
import { appendFileSync, readFileSync } from 'node:fs';
import { join } from 'node:path';
if (process.argv[2] !== 'control' || process.env.RSI_OPERATOR_TOKEN) process.exit(2);
const input = JSON.parse(readFileSync(0, 'utf8'));
if (input.expected === 'stale' || input.expected === 'private-error') {
  console.log(JSON.stringify({error: input.expected === 'stale' ? 'Allowance changed. Refresh and retry.' : '${privateValue}'}));
  process.exitCode = 1;
} else {
  appendFileSync(join(process.env.RSI_OPERATIONS_DIR, 'calls.jsonl'), JSON.stringify(input) + '\\n');
  console.log(JSON.stringify({ok:true, private:'${privateValue}'}));
}
`),
  ]);
  const server = createCockpitServer({ stateDir, operatorToken, controlScript });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise(resolve => server.close(resolve)));
  const url = 'http://127.0.0.1:' + server.address().port;
  const request = (path, options) => fetch(url + path, options);
  const post = (body, headers = {}) => request('/operator/orchestration', {
    method: 'POST', headers: { 'Content-Type': 'application/json', ...headers }, body: JSON.stringify(body),
  });
  return { url, request, post, stateDir };
}

const start = { action: 'start', expected: null, modeVersion: 'initial', mode: 'Manual', tokens: 4000, days: 7 };

test('Observe separates model advice, intake, approval and a recorded dispatch for the same request', () => {
  const view = {local_observer:{status:'reviewed',advice:{signal:'request_diagnosis'}}};
  const observe = (intake, worker) => projectStatus(view, worker, null, false, null, intake).observe;
  const intake = {candidates:[], requested:1, last:{key:'new',state:'queued'}};
  assert.equal(observe(null).requested,null);
  assert.match(observe({candidates:[],requested:0}).diagnosis,/recommended diagnosis.*no request/i);
  assert.match(observe(intake,{logs:[{key:'old',type:'dispatch'}]}).diagnosis,/No matching dispatch/);
  assert.match(observe(intake,{pending:{kind:'diagnosis',key:'new'}}).diagnosis,/waiting for operator approval/);
  assert.match(observe(intake,{logs:[{key:'new',type:'dispatch',mode:'Autonomous'}]}).diagnosis,/dispatched.*autonomously/);
  assert.match(observe(intake,{logs:[{key:'new',type:'result'}]}).diagnosis,/completed/);
  assert.match(observe(intake,{logs:[{key:'new',type:'reply',decision:'reject'}]}).diagnosis,/declined/);
  view.local_observer.status = 'deferred';
  assert.equal(observe(intake).decision,'Review deferred');
});

test('only the operator gets device identities from the same Studio, store and snapshot', async t => {
  const {request, stateDir} = await fixture(t, token);
  const view = join(stateDir, 'view');
  const snapshot = JSON.parse(await readFile(join(view, 'status.json'), 'utf8'));
  const studio = {listener:'fixture', root:'/fixture', active:true, runs:[]};
  snapshot.studios = [studio];
  await writeFile(join(view, 'status.json'), JSON.stringify(snapshot));
  const binding = {...studio, hostDevice:'studio-a', labState:'Mailbox peer online',
    labDevices:[{id:'192.0.2.1:123', hostname:'peer-a', model:null}]};
  const file = join(view, 'studio-devices.json');
  const read = async () => (await (await request('/status.json',
    {headers:{'X-RSI-Operator':token}})).json()).operatorSources.studios[0];
  await writeFile(file, JSON.stringify({at:snapshot.at, studios:[binding]}));
  assert.deepEqual((await read()).labDevices, binding.labDevices);
  assert.ok(!(await (await request('/status.json')).text()).includes('peer-a'));
  assert.equal((await request('/view/studio-devices.json')).status, 404);
  for (const [at, item] of [['earlier',binding], [snapshot.at,{...binding, root:'/other'}],
    [snapshot.at,{...binding, listener:'other'}]]) {
    await writeFile(file, JSON.stringify({at, studios:[item]}));
    assert.deepEqual((await read()).labDevices, []);
  }
});

test('public routes expose only published aggregates and cannot invoke controls', async t => {
  const { url, request, post, stateDir } = await fixture(t, token);
  const home = await request('/live/');
  assert.match(home.url, /\/factory-cockpit\/rsi\.html$/);
  assert.match(await home.text(), /Recursive Self-Improvement Loop/);
  assert.match(home.headers.get('content-security-policy'), /script-src 'self'/);
  assert.equal((await request('/factory-cockpit/cockpit.js')).status, 200);
  assert.equal((await request('/factory-cockpit/fonts/geist-mono-latin.woff2')).status, 200);
  assert.equal((await request('/operator/run-evidence/'+'a'.repeat(24))).status,403);
  for (const target of ['/operator/orchestration', '/view/status.json', '/orchestrator/status.json',
    '/map.json', '/loop/seeded-router-recording.json', '/factory-cockpit/%2e%2e/server.mjs']) {
    assert.equal((await request(target)).status, 404, target);
  }
  const status = await request('/status.json');
  const raw = await status.text();
  for (const item of [privateValue, '85192', approval, evidence, 'Check model latency', 'request-id', 'run-fixture', 'private-start-id', 'modeVersion']) {
    assert.ok(!raw.includes(item), item);
  }
  const data = JSON.parse(raw);
  assert.ok(!raw.includes('startup_probe'));
  assert.equal(data.operator, false);
  assert.equal(data.sources.monitoredRuns, 1);
  assert.equal(data.sources.failedRuns, 1);
  assert.equal(data.map.files, 1);
  assert.equal(data.map.gaps, 1);
  assert.equal(data.observe.decision,'Continue monitoring');
  assert.match(data.observe.diagnosis,/No eligible candidates/);
  assert.equal(data.observe.detail,undefined);
  assert.equal(data.usage.tokens, 3);
  assert.equal(data.resources.cpuLimit, 14);
  assert.deepEqual(data.resources.gpus, [{ utilization: 38, memory: 512, memoryTotal: 2048 }]);
  assert.deepEqual(data.usage.workers, [{ role: 'Research run', count: 1 }, { role: 'Other', count: 1 }]);
  assert.deepEqual(data.orchestration.pending, { kind: 'diagnosis' });
  assert.deepEqual(data.reportHandoff, { total: 12, counts: Object.fromEntries(handoffStatuses.map(state => [state, 2])) });
  assert.equal(data.operatorReportHandoff, undefined);
  assert.doesNotMatch(raw, /handoff-rejected|Report scan interrupted|Receipt mismatch|Baseline missing|source-fixture|reproduction-fixture|assessment-fixture|opportunity-fixture/);
  assert.equal((await post(start, { Origin: url })).status, 403);
  const hostile = await new Promise((resolve, reject) => {
    get(url + '/status.json', { headers: { Host: 'other.test' } }, response => {
      response.resume();
      resolve(response.statusCode);
    }).once('error', reject);
  });
  assert.equal(hostile, 403);
  await assert.rejects(readFile(join(stateDir, 'calls.jsonl')), { code: 'ENOENT' });
});

test('operator requests require the session key and same origin and preserve stale-state errors', async t => {
  const { post, request, url, stateDir } = await fixture(t, token);
  const headers = { Origin: url, 'X-RSI-Operator': token };
  assert.equal((await request('/status.json', { headers: { 'X-RSI-Operator': 'c'.repeat(64) } })).status, 403);
  const response = await request('/status.json', { headers });
  const data = await response.json();
  assert.equal(data.operator, true);
  const lookup = data.operatorEvents.find(row => row.stage === 'Capsule lookup');
  assert.equal(lookup.message, 'Awaiting evidence for startup_probe.');
  assert.ok(lookup.refs.some(field => field.value === evidence));
  assert.equal(data.observe.detail,'Watch [redacted]');
  assert.deepEqual(data.operatorSources.map.scope.included,[privateValue]);
  assert.equal(data.operatorSources.map.gaps[0].reason,'Outside scope');
  assert.equal(data.operatorSources.map.readiness[0].status,'unavailable');
  assert.equal(response.headers.get('cache-control'), 'no-store');
  assert.equal(data.orchestration.modeVersion, 'initial');
  assert.equal(data.orchestration.state, 'Waiting: [redacted]');
  assert.equal(data.orchestration.logs.at(-1).message, 'Operator rejected the proposed fix.');
  assert.equal(data.orchestration.pending.approval, approval);
  assert.equal(data.orchestration.pending.quantity, 'Time to first token');
  assert.match(data.orchestration.pending.message, /Check model latency/);
  assert.deepEqual(data.orchestration.pending.evidence, [evidence]);
  assert.doesNotMatch(JSON.stringify(data.orchestration.pending), /PRIVATE-PROBE|fixture-secret|192\.0\.2\.12/);
  assert.equal(data.operatorSources.observers[0].receipt.run, data.orchestration.pending.runId);
  assert.equal(data.operatorSources.failedRuns[0].observed, true);
  assert.equal(data.operatorSources.failedRuns[0].summary, 'Fixture warmup failed.');
  assert.equal(data.operatorSources.map.files[0].sha256, evidence);
  const handoff = data.operatorReportHandoff;
  assert.equal(handoff.error, 'Report scan interrupted at [redacted].');
  assert.deepEqual(handoff.items.map(item => item.status), handoffStatuses);
  assert.equal(handoff.items.find(item => item.status === 'waiting_report').reportSha256, null);
  assert.equal(handoff.items.find(item => item.status === 'rejected').reason, 'Receipt mismatch at [redacted].');
  assert.equal(handoff.items.find(item => item.status === 'needs_evidence').reason, 'Baseline missing.');
  assert.deepEqual(handoff.items.find(item => item.status === 'resumed'), {
    status: 'resumed', runId: 'run-fixture', requestId: 'handoff-resumed', taskId: 'task-private',
    packageId: 'package-private', receiptId: 'receipt-private', releaseDigest: approval, reportSha256: evidence,
    receiptSha256: evidence, reason: null, reproductionKey: 'reproduction-fixture', sourceId: 'source-fixture',
    comparisonRefs: [],
    assessmentRefs: [{ id: 'assessment-fixture', sha256: evidence }, { id: 'assessment-secondary', sha256: null }],
    opportunityRefs: [{ id: 'opportunity-fixture', sha256: approval }],
  });
  assert.equal((await post(start, { 'X-RSI-Operator': token })).status, 403);
  assert.equal((await post(start, { ...headers, Origin: 'https://other.test' })).status, 403);
  assert.equal((await post({ ...start, expected: undefined }, headers)).status, 400);
  assert.equal((await post({ ...start, tokens: 0 }, headers)).status, 400);
  assert.equal((await post({ ...start, tokens: 4000.1 }, headers)).status, 400);
  const result = await post(start, headers);
  assert.equal(result.status, 200);
  assert.deepEqual(await result.json(), { ok: true });
  const move = { action: 'mode', expected: 'budget/1', modeVersion: 'initial', mode: 'Autonomous' };
  assert.equal((await post(move, headers)).status, 200);
  const reply = { action: 'reply', expected: 'budget/1', key: 'request-id', kind: 'diagnosis', approval, text: 'approve' };
  assert.equal((await post(reply, headers)).status, 200);
  const conflict = await post({ ...move, expected: 'stale' }, headers);
  assert.equal(conflict.status, 409);
  assert.equal((await conflict.json()).error, 'Allowance changed. Refresh and retry.');
  const failure = await post({ ...move, expected: 'private-error' }, headers);
  assert.equal(failure.status, 503);
  assert.doesNotMatch(await failure.text(), new RegExp(privateValue));
  const calls = (await readFile(join(stateDir, 'calls.jsonl'), 'utf8')).trim().split('\n').map(JSON.parse);
  assert.deepEqual(calls, [start, move, reply]);
});

test('an instance without an operator key rejects writes even when a key is presented', async t => {
  const { url, request, post } = await fixture(t);
  const headers = { Origin: url, 'X-RSI-Operator': token };
  assert.equal((await request('/status.json')).status, 200);
  assert.equal((await request('/status.json', { headers })).status, 403);
  assert.equal((await post(start, headers)).status, 403);
});

test('first Start reaches the real orchestrator and persists the allowance in an initialized workspace', async t => {
  const stateDir = await mkdtemp(join(tmpdir(), 'rsi-cockpit-live-'));
  t.after(() => rm(stateDir, { recursive: true, force: true }));
  const factory = join(stateDir, 'factory');
  const workspace = join(stateDir, 'controller');
  await mkdir(factory);
  await rsi(['init', '--factory', factory, '--workspace', workspace], { write() {} });
  const server = createCockpitServer({ stateDir, operatorToken: token });
  server.listen(0, '127.0.0.1');
  await once(server, 'listening');
  t.after(() => new Promise(resolve => server.close(resolve)));
  const origin = 'http://127.0.0.1:' + server.address().port;
  const response = await fetch(origin + '/operator/orchestration', {
    method: 'POST', headers: { Origin: origin, 'X-RSI-Operator': token, 'Content-Type': 'application/json' },
    body: JSON.stringify(start),
  });
  assert.deepEqual(await response.json(), { ok: true });
  assert.equal(response.status, 200);
  await rsi(['status', '--workspace', workspace], { write: status => {
    assert.equal(status.budget.tokens, start.tokens);
    assert.equal(status.budget.budget_unit, 'codex_tokens');
    assert.equal(status.budget.autonomy_level_ceiling, 'A1');
  } });
});
