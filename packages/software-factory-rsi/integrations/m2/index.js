import { execFile } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { lookupTracedMeasurement } from '../diagnosis/index.js';

const run = promisify(execFile);
const reader = fileURLToPath(new URL('./trace.py', import.meta.url));

/** An optional Lab-owned lookup returns records in the projection documented in README. */
async function attachLabTrials(trace, lookup) {
  for (const request of trace.requests) {
    if (!request.release_digest) continue;
    const key = { factory_run_id: trace.run_id, request_id: request.request_id, release_digest: request.release_digest };
    const rows = await lookup({ ...key });
    if (!Array.isArray(rows)) throw new TypeError('Expected a list of Lab trials');
    const seen = new Set();
    request.lab_trials = rows.map(row => {
      if (!row || Object.entries(key).some(([field, value]) => row[field] !== value)) {
        throw new Error('Lab trial identifies a different run, request or release');
      }
      const id = JSON.stringify([row.lab_id, row.trial_id]);
      if (![row.lab_id, row.trial_id, row.outcome].every(v => typeof v === 'string' && v.trim()) ||
          seen.has(id) || !Array.isArray(row.evidence)) throw new Error('Invalid or duplicate Lab trial');
      seen.add(id);
      const evidence = row.evidence.map(ref => {
        if (!ref || typeof ref.location !== 'string' || !ref.location.trim() ||
            typeof ref.sha256 !== 'string' || !/^[a-f0-9]{64}$/.test(ref.sha256)) {
          throw new Error('Lab evidence requires a location and SHA-256 digest');
        }
        return { location: ref.location, sha256: ref.sha256, verification: 'lab_reported' };
      });
      return { ...key, lab_id: row.lab_id, trial_id: row.trial_id, outcome: row.outcome, evidence };
    });
  }
}

/** Supply these read capabilities to RSI for an explicitly scoped set of development runs. */
export function createM2ObservationAdapter({
  factoryHome, developmentRunIds, originHome, verifyFiles = false, lookupLabTrials, corpusPath, journal,
  python = process.platform === 'win32' ? 'python' : 'python3',
}) {
  if (!factoryHome || !Array.isArray(developmentRunIds) ||
      !developmentRunIds.every(id => typeof id === 'string' && /^[a-f0-9]{24}$/.test(id))) {
    throw new TypeError('A Factory home and explicit development run IDs are required');
  }
  const scope = new Set(developmentRunIds);
  async function readFactoryTrace(id) {
    if (!scope.has(id)) throw new Error('Run outside configured development scope');
    const args = ['-I', '-B', reader, '--home', factoryHome, '--run-id', id];
    if (originHome) args.push('--origin-home', originHome);
    if (verifyFiles) args.push('--verify-files');
    const { stdout } = await run(python, args, { maxBuffer: 64 * 1024 * 1024, windowsHide: true });
    return JSON.parse(stdout);
  }
  async function readTrace(id) {
    const trace = await readFactoryTrace(id);
    if (lookupLabTrials) await attachLabTrials(trace, lookupLabTrials);
    return trace;
  }
  async function readRuns({ finished_only, visibility }) {
    if (finished_only !== true || visibility !== 'development') throw new Error('Unsupported run scope');
    const runs = [];
    for (const id of scope) {
      const trace = await readTrace(id);
      if (trace.finished) {
        runs.push({ id, task_id: trace.task_id, status: 'finished', visibility, environment_ref: null,
          signals: [], unavailable: ['No reviewed metric, baseline and frozen-environment mapping'], trace });
      }
    }
    return runs;
  }
  async function lookupMeasurement(selector) {
    const trace = await readFactoryTrace(selector.runId);
    return lookupTracedMeasurement(trace, selector, { python, corpusPath, journal });
  }
  return { readTrace, readRuns, lookupMeasurement };
}
