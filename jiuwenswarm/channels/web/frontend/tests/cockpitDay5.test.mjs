import assert from 'node:assert/strict';
import test from 'node:test';

import {
  cockpitHref,
  readFactoryEntry,
  readFactoryLocation,
} from '../node_modules/.cache/cockpit-day5/softwareFactoryNav.mjs';
import {
  DIMENSION_META,
  DIMENSION_ORDER,
  ROOFLINE_DERIVATIONS,
  buildCockpitArtifact,
  describeStepDetail,
  extractArmComparisonRows,
  formatRooflineSubstitution,
  isLabRequestBlocked,
} from '../node_modules/.cache/cockpit-day5/cockpit/cockpitModel.mjs';

test('ROOFLINE_DERIVATIONS covers all 5 physical product dimensions with inputs, formulas, and Q&A', () => {
  assert.deepEqual(DIMENSION_ORDER, ['decode', 'ttft', 'mem', 'quality', 'p99']);
  assert.equal(DIMENSION_META.ttft.title, 'CLIENT TTFT');
  assert.equal(DIMENSION_META.mem.title, 'PEAK MEM (CGROUP)');

  for (const key of DIMENSION_ORDER) {
    const spec = ROOFLINE_DERIVATIONS[key];
    assert.ok(spec, `Missing Roofline derivation spec for ${key}`);
    assert.ok(spec.inputs.length >= 5, `Expected >= 5 physical inputs for ${key}`);
    assert.ok(spec.formulaBlock.includes('1)'), `Expected step-by-step arithmetic for ${key}`);
    assert.ok(spec.qaTitle.includes('Manager Q&A'), `Expected Manager Q&A title for ${key}`);
    assert.ok(spec.qaAnswer.length > 20, `Expected Manager Q&A answer for ${key}`);
  }
});

test('formatRooflineSubstitution substitutes measured values and honestly flags pending unmeasured seams', () => {
  const decodeMeasured = formatRooflineSubstitution(
    'decode',
    { pct: 88.0, raw_value: 48.2, raw_display: '48.2 tok/s', delta: '+44.3%', measured: true, guard_failed: false },
    null,
  );
  assert.equal(decodeMeasured.isPendingSeam, false);
  assert.match(decodeMeasured.scoreRule, /Observed 48\.2 tok\/s ÷ 54\.8 tok\/s = 88\.0%/);

  const memBlocked = formatRooflineSubstitution(
    'mem',
    { pct: 40.7, raw_value: 114.2, raw_display: '114.2 GiB (OVER 108G)', delta: 'OVER 108G', measured: true, guard_failed: true },
    null,
  );
  assert.equal(memBlocked.isPendingSeam, false);
  assert.match(memBlocked.scoreRule, /EXCEEDED 108\.0 GiB/);

  const p99Unmeasured = formatRooflineSubstitution(
    'p99',
    { pct: null, raw_value: null, raw_display: 'N/A (unmeasured)', delta: null, measured: false, guard_failed: false },
    null,
  );
  assert.equal(p99Unmeasured.isPendingSeam, true);
  assert.match(p99Unmeasured.scoreRule, /pending backend contract\/adapter metric/);
});

test('report_valid: true with outcome: failed is classified as guard-blocked while preserving arm semantics', () => {
  const req = {
    request_id: 'labreq-3333',
    state: 'reported',
    report_valid: true,
    outcome: 'failed',
    valid: null,
    admission_ok: true,
  };
  assert.equal(isLabRequestBlocked(req), true);

  const rows = extractArmComparisonRows(req, null);
  const byKey = Object.fromEntries(rows.map((r) => [r.key, r]));
  assert.equal(byKey.ttft.metricName, 'client_ttft_ms');
  assert.match(byKey.ttft.directionHint, /client_stream_first_token/);
  assert.equal(byKey.mem.metricName, 'cgroup_peak_memory_gib');
  assert.match(byKey.mem.directionHint, /memory_pool: null/);
});

test('Step Focus Spotlight detail, spark-target-spec artifact, and deep-link trace routes round-trip', () => {
  const href = cockpitHref('overview', { trace: 'intent-20261209-01' });
  assert.equal(href, '#factory/cockpit?trace=intent-20261209-01');
  assert.deepEqual(readFactoryEntry(href), {
    view: 'cockpit',
    loop: 'overview',
    trace: 'intent-20261209-01',
  });

  const specArt = buildCockpitArtifact('intent_spec', null, null, null);
  assert.equal(specArt.filename, 'spark-target-spec.md');
  assert.match(specArt.content, /memory_pool: null/);

  const step1Detail = describeStepDetail(1, null, { plan_id: 'plan-8821' }, null);
  assert.match(step1Detail, /deliver → Scheduler/);
});

test('readFactoryLocation resolves direct /software-factory paths straight into Cockpit while preserving hash precedence', () => {
  assert.deepEqual(readFactoryLocation('', '/software-factory', ''), {
    view: 'cockpit',
    loop: 'overview',
  });
  assert.deepEqual(readFactoryLocation('', '/software-factory/', '?loop=benchmark&sub=decode'), {
    view: 'cockpit',
    loop: 'benchmark',
    sub: 'decode',
  });
  assert.deepEqual(readFactoryLocation('', '/software-factory/planner/plan-99', ''), {
    view: 'softwareFactory',
    stage: 'planner',
    planId: 'plan-99',
  });
  assert.deepEqual(readFactoryLocation('#factory/cockpit?loop=lab', '/software-factory', ''), {
    view: 'cockpit',
    loop: 'lab',
  });
  assert.equal(readFactoryLocation('', '/', ''), undefined);
});
