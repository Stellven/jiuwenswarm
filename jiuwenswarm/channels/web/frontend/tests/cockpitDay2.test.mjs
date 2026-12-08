import assert from 'node:assert/strict';
import test from 'node:test';

import {
  cockpitHref,
  factoryHref,
  navigationSection,
  readFactoryEntry,
} from '../node_modules/.cache/cockpit-day2/softwareFactoryNav.mjs';
import {
  E2E_STEPS,
  buildCockpitArtifact,
  computeBenchmarkChartGeometry,
  deriveCompletedStep,
  findMatchingLineage,
  isSnapshotActive,
  rooflineYForPct,
} from '../node_modules/.cache/cockpit-day2/cockpit/cockpitModel.mjs';

test('softwareFactoryNav parses and builds all 5 Cockpit Tier-1 loop routes safely', () => {
  assert.equal(cockpitHref('overview'), '#factory/cockpit');
  assert.equal(
    cockpitHref('benchmark', { sub: 'decode', trace: 'labreq-1111' }),
    '#factory/cockpit?loop=benchmark&sub=decode&trace=labreq-1111',
  );
  assert.equal(cockpitHref('factory', { sub: 'planner' }), '#factory/cockpit?loop=factory&sub=planner');

  const e0 = readFactoryEntry('#factory/cockpit');
  assert.deepEqual(e0, { view: 'cockpit', loop: 'overview' });
  assert.equal(navigationSection(e0), 'softwareFactory');

  const e1 = readFactoryEntry('#factory/cockpit?loop=benchmark&sub=p99&trace=sha256:abcd1234');
  assert.deepEqual(e1, {
    view: 'cockpit',
    loop: 'benchmark',
    sub: 'p99',
    trace: 'sha256:abcd1234',
  });

  const e2 = readFactoryEntry('#software-factory/cockpit?loop=rsi&sub=orchestrator');
  assert.deepEqual(e2, { view: 'cockpit', loop: 'rsi', sub: 'orchestrator' });

  // Unknown loop gracefully falls back to overview
  const eFallback = readFactoryEntry('#factory/cockpit?loop=unknown');
  assert.deepEqual(eFallback, { view: 'cockpit', loop: 'overview' });

  // Reject unsafe sub / trace parameters
  assert.equal(readFactoryEntry('#factory/cockpit?sub=../evil'), undefined);
  assert.equal(readFactoryEntry('#factory/cockpit?trace=<script>'), undefined);

  // Existing Stage 1-3 factory routes remain unaffected
  assert.deepEqual(readFactoryEntry(factoryHref('planner', 'plan-42')), {
    view: 'softwareFactory',
    stage: 'planner',
    planId: 'plan-42',
  });
});

test('cockpitModel 8-step E2E derivation and Roofline chart geometry remain honest', () => {
  assert.equal(E2E_STEPS.length, 8);
  assert.equal(E2E_STEPS[0].short, 'Intent');
  assert.equal(E2E_STEPS[4].short, 'Lab Agent');
  assert.equal(E2E_STEPS[7].short, 'Iterator');

  assert.equal(deriveCompletedStep(null, null), 0);
  assert.equal(
    deriveCompletedStep({ plan: { id: 'p1' }, deliveries: [], lab_requests: [], rsi_handoffs: [], diagnoses: [], future_links: { child_intent_ids: [], admitted_cc_versions: [] } }, null),
    1,
  );
  assert.equal(
    deriveCompletedStep(null, { release_digest: 'sha256:abc', lab_request_id: null, measured: false }),
    2,
  );
  assert.equal(
    deriveCompletedStep(null, { release_digest: 'sha256:abc', lab_request_id: 'req-1', measured: false }),
    3,
  );
  assert.equal(
    deriveCompletedStep(null, { release_digest: 'sha256:abc', lab_request_id: 'req-1', report_sha256: 'deadbeef', measured: true }),
    4,
  );
  assert.equal(
    deriveCompletedStep(null, { measured: true, rsi_driver: { diagnosis_key: 'diag-1', summary: 'jitter' } }),
    6,
  );

  // Roofline Y-scale bounds
  assert.equal(rooflineYForPct(100), 28);
  assert.equal(rooflineYForPct(35), 220);

  const series = [
    {
      cycle: 1,
      generation_label: 'Gen #01',
      tag: 'Baseline',
      measured: true,
      guard_passed: true,
      composite_pct: 60.0,
      dimensions: {
        decode: { pct: 61, raw_display: '33.4 tok/s', measured: true, guard_failed: false },
        ttft: { pct: 54, raw_display: '210 ms', measured: true, guard_failed: false },
        mem: { pct: 76, raw_display: '106.1 GiB', measured: true, guard_failed: false },
        quality: { pct: 100, raw_display: 'Bit-Exact', measured: true, guard_failed: false },
        p99: { pct: 52, raw_display: '31.2 ms', measured: true, guard_failed: false },
      },
    },
    {
      cycle: 2,
      generation_label: 'Gen #02',
      tag: 'In Flight',
      measured: false,
      guard_passed: true,
      composite_pct: null,
      dimensions: {
        decode: { pct: null, raw_display: 'N/A (unmeasured)', measured: false, guard_failed: false },
        ttft: { pct: null, raw_display: 'N/A (unmeasured)', measured: false, guard_failed: false },
        mem: { pct: null, raw_display: 'N/A (unmeasured)', measured: false, guard_failed: false },
        quality: { pct: null, raw_display: 'N/A (unmeasured)', measured: false, guard_failed: false },
        p99: { pct: null, raw_display: 'N/A (unmeasured)', measured: false, guard_failed: false },
      },
    },
  ];

  const geom = computeBenchmarkChartGeometry(series, 'all');
  assert.equal(geom.measuredCoords.length, 1);
  assert.equal(geom.inFlightSlots.length, 1);
  assert.equal(geom.measuredCoords[0].val, 60.0);
  assert.equal(geom.inFlightSlots[0].point.generation_label, 'Gen #02');

  const art = buildCockpitArtifact('lab_report', null, series[0], null);
  assert.equal(art.kind, 'lab_report');
  assert.match(art.content, /factory\.lab-report\/1/);

  const activeSnap = {
    kpi: {
      factory: { active_intents: 0, active_plans: 1, active_schedulers: 0 },
      lab: { running_count: 0 },
    },
    live_benchmark: { in_flight_count: 0 },
    lineages: [{ lineage_id: 'run-1', task_id: 'task-1', anchors: ['run-1', 'labreq-1'] }],
  };
  assert.equal(isSnapshotActive(activeSnap), true);
  assert.equal(findMatchingLineage(activeSnap, null, 'labreq-1')?.lineage_id, 'run-1');
});
