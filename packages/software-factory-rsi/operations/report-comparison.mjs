import { canonicalJSON } from '../rsi/records/index.js';

// Resolve report identities only inside the experiment's authorized development
// runs. Each selector must resolve uniquely, even if two Lab requests share a test.
export async function resolveScope(review, readTrace) {
  const traces = new Map();
  const resolve = async (selector, discovered = false) => {
    const id = selector.run_id;
    if (!review.development_run_ids.includes(id)) throw Error('Comparison selector is outside the authorized development runs');
    if (!traces.has(id)) traces.set(id, await readTrace(id));
    const trace = traces.get(id);
    if (discovered && trace.requests.some(req => req.rsi_reproduction)) return null;
    if (!trace.finished) throw Error('Waiting for the mapped Factory run to finish');
    const matches = [];
    for (const req of trace.requests) {
      if (req.report_status !== 'valid' || req.contract_sha256 !== selector.contract_sha256 ||
          canonicalJSON(req.report.lab) !== canonicalJSON(selector.lab) ||
          (selector.request_id !== undefined && selector.request_id !== req.request_id) ||
          (selector.report_sha256 !== undefined && selector.report_sha256 !== req.report.artifact.sha256)) continue;
      for (const row of req.report.results) {
        if (row.arm === selector.arm && row.test_id === selector.test_id && (row.request ?? null) === selector.request &&
            row.metric === selector.quantity && row.unit === selector.unit &&
            (selector.report_pointer === undefined || selector.report_pointer === row.report_pointer)) {
          matches.push({...selector, request_id:req.request_id, report_sha256:req.report.artifact.sha256, report_pointer:row.report_pointer});
        }
      }
    }
    if (!matches.length && discovered) return null;
    if (matches.length !== 1) throw Error(matches.length ? 'Ambiguous report cells in the authorized comparison scope' :
      'Missing report cell in the authorized comparison scope');
    return matches[0];
  };
  const resolvePair = async pair => ({...pair, measurement:await resolve(pair.measurement), baseline:await resolve(pair.baseline)});
  const measurements = [];
  for (const pair of review.mapping.measurements) {
    const measurement = await resolve(pair.measurement, pair.discovered);
    if (measurement) measurements.push({target_ref:pair.target_ref,measurement,baseline:await resolve(pair.baseline)});
  }
  const targets = [];
  for (const target of review.targets) targets.push(target.reproduction ?
    {...target,reproduction:await resolvePair(target.reproduction)} : target);
  return {...review, mapping:{...review.mapping, measurements}, targets};
}
