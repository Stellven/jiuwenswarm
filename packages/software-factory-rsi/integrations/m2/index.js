import { execFile } from 'node:child_process';
import { realpath } from 'node:fs/promises';
import { join } from 'node:path';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { lookupTracedMeasurement } from '../diagnosis/index.js';
import { factoryHomes, observerDatabase } from './observer.js';
import { withObserverSnapshot } from './observer-store.js';
import { indexMetricMapping, projectMetricComparison, validateComparison } from './ttft.js';

const run = promisify(execFile);
const reader = fileURLToPath(new URL('./trace.py', import.meta.url));
const isReproductionRun = trace => trace.requests.some(request => request.rsi_reproduction === true);
const recurrenceGap = 'Native RSI reproduction runs are unavailable for recurrence';

export function isRetryableReportEvidenceGap(reason) {
  return [
    'M2 trace failed:', 'Authoritative M2 Factory trace could not be read',
    'PR04 observer journal is unavailable', 'PR04 observer journal changed while copying',
    'Factory run is unobserved or its scheduler home is unavailable', 'Waiting for the mapped Factory run to finish',
    'requires a finished Factory run', 'No matching PR04 observer receipt',
  ].some(message => reason.includes(message));
}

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
  observerWorkspace, measurementMapping,
  python = process.platform === 'win32' ? 'python' : 'python3',
}) {
  if (!factoryHome || !Array.isArray(developmentRunIds) ||
      !developmentRunIds.every(id => typeof id === 'string' && /^[a-f0-9]{24}$/.test(id))) {
    throw new TypeError('A Factory home and explicit development run IDs are required');
  }
  const scope = new Set(developmentRunIds);
  if (measurementMapping !== undefined && !observerWorkspace) {
    throw new TypeError('A PR04 observer workspace is required for a reviewed measurement mapping');
  }
  const mappingSchema = measurementMapping?.schema;
  const mapping = measurementMapping === undefined ? new Map() : indexMetricMapping(measurementMapping, scope);
  async function readFactoryTrace(id, home = factoryHome, original = originHome) {
    if (!scope.has(id)) throw new Error('Run outside configured development scope');
    const args = ['-I', '-B', '-X', 'utf8', reader, '--home', home, '--run-id', id];
    if (original) args.push('--origin-home', original);
    if (verifyFiles) args.push('--verify-files');
    try {
      const { stdout } = await run(python, args, { maxBuffer: 64 * 1024 * 1024, windowsHide: true });
      return JSON.parse(stdout);
    } catch (error) {
      const detail = error.stderr?.trim();
      if (detail?.startsWith('M2 trace failed:')) throw new Error(detail.slice(0, 1000));
      throw new Error('Authoritative M2 Factory trace could not be read', { cause: error });
    }
  }
  async function withObserver(action) {
    if (!observerWorkspace) throw new Error('A PR04 observer workspace is required for measured comparisons');
    return withObserverSnapshot(join(observerWorkspace, observerDatabase), async observer => {
      const root = await realpath(factoryHome);
      const source = observer.source();
      const pinnedOrigin = source.origin_home ?? source.factory_home;
      const relocated = source.factory_home !== root;
      if ((relocated || originHome != null) && originHome !== pinnedOrigin) {
        throw new Error('PR04 observer workspace is bound to another Factory root or origin');
      }
      const homes = new Map();
      for await (const candidate of factoryHomes(root, relocated ? pinnedOrigin : source.origin_home)) {
        homes.set(candidate.original || candidate.home, candidate);
      }
      const traces = new Map();
      const readObserved = id => {
        if (!scope.has(id)) throw new Error('Run outside configured development scope');
        if (!traces.has(id)) traces.set(id, (async () => {
          const discovered = observer.run(id);
          const candidate = homes.get(discovered?.source_home);
          if (!candidate) throw new Error('Factory run is unobserved or its scheduler home is unavailable');
          const trace = await readFactoryTrace(id, candidate.home, candidate.original);
          if (trace.task_id !== discovered.task_id) throw new Error('Observer run differs from the authoritative Factory trace');
          return { trace, discovered };
        })());
        return traces.get(id);
      };
      const readPair = async (pair, definition, guards) => {
        const measurement = await readObserved(pair.measurement.run_id);
        const baseline = await readObserved(pair.baseline.run_id);
        if (isReproductionRun(baseline.trace)) throw new Error('Native RSI reproduction runs are unavailable as a baseline');
        return projectMetricComparison(pair, measurement, baseline, observer, definition, guards);
      };
      return action({ readObserved, readPair });
    });
  }
  async function readTrace(id) {
    const trace = observerWorkspace
      ? await withObserver(async ({ readObserved }) => (await readObserved(id)).trace)
      : await readFactoryTrace(id);
    if (lookupLabTrials) await attachLabTrials(trace, lookupLabTrials);
    return trace;
  }
  async function readRuns({ finished_only, visibility, includeReceiptIdentity = false }) {
    if (finished_only !== true || visibility !== 'development') throw new Error('Unsupported run scope');
    if (observerWorkspace) return withObserver(async ({ readObserved, readPair }) => {
      const runs = [];
      for (const id of scope) {
        let trace;
        try {
          ({ trace } = await readObserved(id));
        } catch (error) {
          runs.push({ id, status: 'unavailable', visibility, signals: [], unavailable: [error.message] });
          continue;
        }
        if (!trace.finished) {
          if (includeReceiptIdentity) runs.push({id, status:'unavailable', visibility, signals:[],
            unavailable:['Waiting for the mapped Factory run to finish']});
          continue;
        }
        const record = { id, task_id: trace.task_id, status: 'finished', visibility, environment_ref: null,
          signals: [], unavailable: [] };
        if (isReproductionRun(trace)) {
          record.unavailable.push(recurrenceGap);
          runs.push(record);
          continue;
        }
        const pairs = mapping.get(id) ?? [];
        if (!pairs.length) record.unavailable.push('No reviewed metric, baseline and frozen-environment mapping');
        for (const pair of pairs) {
          try {
            const { signal, measurement } = await readPair(pair, validateComparison(pair, scope, mappingSchema));
            record.signals.push(includeReceiptIdentity ? {...signal, observer_receipt_ref:measurement.receipt_ref} : signal);
          } catch (error) {
            record.unavailable.push(error.message);
          }
        }
        // Comparability belongs to each cell when a run measures multiple conditions.
        if (record.signals.length) {
          record.inputs_approved = true;
          record.environment_ref = record.signals[0].environment_ref;
        }
        runs.push(record);
      }
      return runs;
    });
    const runs = [];
    for (const id of scope) {
      const trace = await readTrace(id);
      if (trace.finished) {
        runs.push({ id, task_id: trace.task_id, status: 'finished', visibility, environment_ref: null,
          signals: [], unavailable: [isReproductionRun(trace) ? recurrenceGap :
            'No reviewed metric, baseline and frozen-environment mapping'], trace });
      }
    }
    return runs;
  }
  async function readComparison(pair, guards = []) {
    pair = structuredClone(pair);
    const definition = validateComparison(pair, scope);
    return withObserver(({ readPair }) => readPair(pair, definition, guards));
  }
  async function lookupMeasurement(selector) {
    const trace = observerWorkspace
      ? await withObserver(async ({ readObserved }) => (await readObserved(selector.runId)).trace)
      : await readFactoryTrace(selector.runId);
    return lookupTracedMeasurement(trace, selector, { python, corpusPath, journal });
  }
  return { readTrace, readRuns, readComparison, lookupMeasurement };
}
