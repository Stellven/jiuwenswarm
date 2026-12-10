import { measuredMetric, opportunityMetric } from '../integrations/m2/ttft.js';
import { canonicalJSON } from '../rsi/records/index.js';

// These are descriptive comparisons inside one admitted report. Cross-run
// equivalence and Factory change authority come only from a trusted scope.
export function compareSealedArms(request) {
  const {comparison_plan:plan, report} = request;
  const comparisons = [];
  const unavailable = reason => ({comparisons:[], reason});
  if (!request.admitted_release_digest || report.outcome !== 'completed' || report.not_run.length ||
      report.setup?.deviations?.length || report.checks.some(row => row.verdict !== 'pass')) {
    return unavailable('Automatic comparison requires completed, admitted measurements with passing checks and no declared deviations');
  }
  const roles = Array.isArray(plan.arms) ? plan.arms : [];
  for (const test of plan.tests) {
    for (const metric of test.measure ?? []) {
      const declared = plan.metrics?.[metric];
      const semantics = opportunityMetric(metric, declared?.unit);
      if (!semantics) continue;
      if (declared.better !== semantics.direction) return unavailable('The contract metric direction differs from RSI policy');
      const role = name => roles.filter(row => row.role === name && test.arms.includes(row.id)).map(row => row.id);
      const bases = role('baseline'), candidates = role('candidate');
      if (!bases.length) bases.push(...role('reference'));
      const base = test.compare?.base ?? bases[0], candidate = test.compare?.candidate ?? candidates[0];
      if (!base || !candidate || base === candidate || ![base,candidate].every(arm =>
        test.arms.includes(arm) && Object.hasOwn(request.arms, arm)) ||
          bases.some(id => id !== base) || candidates.some(id => id !== candidate)) {
        return unavailable('The sealed test does not identify an unambiguous baseline and candidate');
      }
      for (const workload of test.requests?.length ? test.requests : [null]) {
        const read = arm => {
          const rows = report.results.filter(row => row.test_id === test.id && row.arm === arm &&
            (row.request ?? null) === workload && row.metric === metric);
          if (rows.length !== 1 || rows[0].unit !== semantics.unit) throw Error('Missing, ambiguous or mismatched report cell');
          for (const required of plan.tests.filter(item => item.check && item.arms.includes(arm))) {
            const checks = report.checks.filter(row => row.test_id === required.id && row.check === required.check &&
              (row.arm === arm || row.arm == null));
            if (checks.length !== 1 || checks[0].verdict !== 'pass') throw Error('Missing mandatory Lab check for compared arm');
          }
          return {arm, pointer:rows[0].report_pointer, value:measuredMetric(rows[0], semantics, {}, metric).value,
            ...(rows[0].capsule_execution && {capsule_execution:rows[0].capsule_execution})};
        };
        try {
          const baseline = read(base), treatment = read(candidate);
          const delta = treatment.value - baseline.value;
          const improvement = semantics.direction === 'higher' ? delta : -delta;
          comparisons.push({test_id:test.id, request:workload, metric, unit:semantics.unit,
            direction:semantics.direction, aggregation:semantics.aggregation, baseline, candidate:treatment,
            effect:improvement === 0 ? 'unchanged' : improvement > 0 ? 'improved' : 'regressed'});
        } catch (error) { return unavailable(error.message); }
      }
    }
  }
  return {comparisons, reason:comparisons.length ? null : 'No paired governed metric is declared by the sealed contract and test'};
}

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
