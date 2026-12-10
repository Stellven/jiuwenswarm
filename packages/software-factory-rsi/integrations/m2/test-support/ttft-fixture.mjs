import { mkdirSync, mkdtempSync, renameSync, rmSync, writeFileSync } from 'node:fs';
import { realpath } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import { dirname, join, posix, win32 } from 'node:path';
import { DatabaseSync } from 'node:sqlite';
import { canonicalJSON, digest } from '../../../rsi/records/index.js';
import { observeFactory } from '../observer.js';
import { ttftMappingSchema } from '../ttft.js';

export function writeRun(home, sourceHome, task, { baseline = false, editReport, editPackage, metric, envelope={}, idemKey = 'first' } = {}) {
  mkdirSync(home, { recursive: true });
  const db = new DatabaseSync(join(home, 'factory.sqlite'));
  try {
    db.exec(`
      CREATE TABLE tasks(task_id);
      CREATE TABLE decisions(task_id, rev, action);
      CREATE TABLE observations(task_id, obs_id, kind, "values", source_artifacts, host_run);
      CREATE TABLE artifacts(task_id, artifact_id, size, sha256, media_type, location, complete);
      CREATE TABLE attempts(task_id, attempt_id, kind, state);
    `);
    db.prepare('INSERT INTO tasks VALUES (?)').run(task);
    db.prepare('INSERT INTO decisions VALUES (?,1,?)').run(task, '{"type":"accept"}');
    const observation = db.prepare("INSERT INTO observations VALUES (?,?,?,?,?,'{}')");
    function put(id, doc) {
      const bytes = canonicalJSON(doc) + '\n';
      const sha256 = digest(bytes);
      const location = `artifacts/${sha256.slice(0, 2)}/${sha256}`;
      mkdirSync(dirname(join(home, location)), { recursive: true });
      writeFileSync(join(home, location), bytes);
      db.prepare("INSERT INTO artifacts VALUES (?,?,?,?,'application/json',?,1)")
        .run(task, id, Buffer.byteLength(bytes), sha256, location);
      return sha256;
    }
    const arm = baseline ? 'A' : 'C3';
    const alternate = arm === 'A' ? 'C3' : 'A';
    const test_id = 'timing';
    const request = metric?.aggregation === 'single' ? null : 'p512';
    const quantity = metric?.quantity ?? 'client_ttft_ms';
    const higherIsBetter = metric?.direction === 'higher';
    const value = baseline === higherIsBetter ? 20 : 10;
    const lab = { kind: 'operator', name: 'example-lab' };
    const contract = { id: 'contract', sha256: digest('contract content') };
    const lab_task = {
      lab_task_id: 'latency',
      constraints: { lab_profile: 'spark-gb10' },
      arms: { [arm]: { subject: arm }, [alternate]: { subject: alternate } },
      tests: [
        { id: test_id, arms: [arm], measure: [quantity], ...(request ? { requests: [request] } : {}) },
        { id: 'output-parity', arms: [arm], check: 'output-match' },
        { id: 'other-check', arms: [arm, alternate], check: 'shared-output-match' },
        { id: 'skipped', arms: [arm], check: 'resource-use' },
      ],
    };
    const launchArms = { [arm]: { argv: ['server'] } };
    const releaseDocument = {
      schema: 'factory.release/1',
      launch: { arms: launchArms, digest: digest(launchArms) },
      run_record: { sha256: digest(sourceHome), size: Buffer.byteLength(sourceHome) },
    };
    const release_digest = digest(releaseDocument);
    put('release:' + release_digest, releaseDocument);
    const pkg = {
      schema: 'factory.lab-package/1', origin: { task_id: task }, lab_task, contract,
      release: { digest: release_digest, document: releaseDocument },
      subjects: Object.fromEntries([arm, alternate].map(id =>
        [id, { kind: 'native_build', identity: { executable_sha256: digest(id) } }])),
    };
    editPackage?.(pkg);
    const package_id = 'labpkg-' + digest(pkg).slice(0, 32);
    const packageArtifact = 'lab-package:' + package_id;
    put(packageArtifact, { ...pkg, package_id });
    const idem_key = idemKey;
    const request_id = 'labreq-' + digest([task, package_id, idem_key].join('\0')).slice(0, 24);
    observation.run(task, request_id + ':request', 'lab_request',
      JSON.stringify({ request_id, package_id, idem_key, release_digest, contract: contract.id, lab_task_id: lab_task.lab_task_id }),
      JSON.stringify([packageArtifact]));
    const body = {
      schema: 'factory.lab-report/1', request_id, package_id, contract, lab_task_id: lab_task.lab_task_id,
      lab, outcome: 'completed', summary: 'Fixture latency and output parity',
      setup: { profile: 'spark-gb10', runner: 'streamed requests', deviations: [] },
      admission: { schema: 'factory.admission/1', decision: 'admitted', release_digest,
        launch_digest: releaseDocument.launch.digest, request_id, package_id, contract_sha256: contract.sha256 },
      results: [{ test_id, arm, ...(request ? { request } : {}), metric: quantity, unit: metric?.unit ?? 'ms',
        ...(metric?.aggregation === 'single' ? { statistic: 'single', value } : { samples: [value - 1, value, value + 1] }) }],
      checks: [{ test_id: 'output-parity', check: 'output-match', arm, verdict: 'pass' },
        { test_id: 'other-check', check: 'shared-output-match', arm: alternate, verdict: 'pass' },
        { test_id: 'skipped', check: 'resource-use', verdict: 'pass' }],
      limits: [], files: [], not_run: [],
    };
    editReport?.(body);
    const file = request_id + ':report.json';
    const report_sha256 = put(file, { ...envelope, schema: 'factory.lab-message/1', type: 'report', sender: 'lab', request_id, body, files: [] });
    observation.run(task, request_id + ':report', 'lab_report',
      JSON.stringify({ ...body, release_digest, valid: true }), JSON.stringify([file]));
    const ref = id => ({ id, sha256: digest(id) });
    return {
      run_id: digest(sourceHome + '\0' + task).slice(0, 24),
      request_id, report_pointer: '/body/results/0', report_sha256, contract_sha256: contract.sha256,
      test_id, request, arm, lab, lab_profile: 'spark-gb10',
      hardware_ref: ref('spark-host-1'), environment_ref: ref('frozen-spark-environment'),
      workload_ref: ref('pinned-p512-inputs'), protocol_ref: ref('unprofiled-warm-requests'),
      model_ref: ref('pinned-model'), boundary: 'client_send_to_first_streamed_token',
      aggregation: 'median', profiler_attached: false, ...metric,
    };
  } finally {
    db.close();
  }
}

export async function createTTFTFixture(t, {
  python = process.env.RSI_TEST_PYTHON, editReport, editPackage, originHome = '/original/factory', metric, reproductionKey,
} = {}) {
  const directory = mkdtempSync(join(tmpdir(), 'rsi-ttft-test-'));
  t.after(() => rmSync(directory, { recursive: true, force: true }));
  const factory = join(directory, 'factory');
  mkdirSync(factory);
  const factoryHome = await realpath(factory);
  const observerWorkspace = join(directory, 'observer');
  const pinnedOrigin = originHome ?? factoryHome;
  const originPath = pinnedOrigin.startsWith('/') ? posix : win32;
  const baseline = writeRun(factoryHome, pinnedOrigin, 'baseline-task', { baseline: true, metric });
  const pair = (scheduler, task, idemKey) => ({
    target_ref: { id: 'target/engine', sha256: digest('target/engine') },
    measurement: writeRun(join(factoryHome, scheduler), originPath.join(pinnedOrigin, scheduler), task,
      { editReport, editPackage, metric, idemKey }),
    baseline: structuredClone(baseline),
  });
  const measurements = [
    pair('sched-one', 'task-one'),
    pair('sched-two', 'task-two'),
    pair('sched-three', 'task-one'),
  ];
  const reproduction = pair('sched-reproduction', 'reproduction-task', reproductionKey);
  const observe = () => observeFactory({factoryHome, originHome, workspace:observerWorkspace, python, once:true});
  const receiveReproduction = async idemKey => {
    // Retain the old inode while publishing the replacement database.
    renameSync(join(factoryHome, 'sched-reproduction'), join(directory, 'previous-reproduction'));
    const received = pair('sched-reproduction', 'reproduction-task', idemKey);
    await observe();
    return received.measurement;
  };
  const measurementMapping = { schema: metric ? 'software-factory-rsi/m2-metric-mapping/1' : ttftMappingSchema, measurements };
  const developmentRunIds = [baseline.run_id, ...measurements.map(pair => pair.measurement.run_id),
    reproduction.measurement.run_id];
  const mappingPath = join(directory, 'mapping.json');
  const reproductionPath = join(directory, 'reproduction.json');
  writeFileSync(mappingPath, JSON.stringify(measurementMapping));
  writeFileSync(reproductionPath, JSON.stringify(reproduction));
  const status = await observe();
  if (status.processed_reports !== developmentRunIds.length) {
    throw new Error(`Fixture reports were not observed: ${JSON.stringify(status.last_error)}`);
  }
  return { directory, factoryHome, originHome, observerWorkspace, developmentRunIds, measurementMapping,
    reproduction, baseline, mandatoryTests: ['output-match'], mappingPath, reproductionPath, python, receiveReproduction };
}
