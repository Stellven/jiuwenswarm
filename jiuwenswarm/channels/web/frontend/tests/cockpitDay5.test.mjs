import assert from 'node:assert/strict';
import test from 'node:test';

import {
  cockpitHref,
  optimizeHref,
  readFactoryEntry,
  readFactoryLocation,
} from '../node_modules/.cache/cockpit-day5/softwareFactoryNav.mjs';
import {
  defaultSimplePlan,
  deriveSimpleProgressState,
  extractBestSimpleResult,
  extractRecentSimpleImprovements,
  parseOptimizeChatMessage,
} from '../node_modules/.cache/cockpit-day5/cockpit/optimizeModel.mjs';
import {
  DIMENSION_META,
  DIMENSION_ORDER,
  DUAL_ROOFLINE_BOUNDS,
  HARDWARE_MODEL_PROFILES,
  ROOFLINE_DERIVATIONS,
  buildCockpitArtifact,
  buildContinuousRunSchedule,
  buildHillClimbTrajectory,
  candidateDecodeLabel,
  computeDualLogLogRoofline,
  computeNormalizedRooflineGeometry,
  computeWaveDualLogLogRoofline,
  describeStepDetail,
  dualLogX,
  dualLogYTtft,
  dualLogYThroughput,
  extractArmComparisonRows,
  formatHumanCampaignLabel,
  formatHumanLabRequestLabel,
  formatHumanMachineId,
  formatHumanWaveLabel,
  formatRooflineSubstitution,
  isLabRequestBlocked,
  layoutTaskGraphNodes,
  matchesBenchmarkScope,
  resolveActiveHardwareProfile,
  rooflineRampPct,
  scopedWaveCandidates,
  sortModelsForTargetProfile,
} from '../node_modules/.cache/cockpit-day5/cockpit/cockpitModel.mjs';

test('only candidates still awaiting execution show Planned', () => {
  const row = { decode_tok_s: null, evaluated: false };
  assert.equal(candidateDecodeLabel(row), 'Planned');
  assert.equal(candidateDecodeLabel({ ...row, evaluated: true }), 'Unavailable');
  for (const screen_status of ['screened_out', 'screen_failed', 'screen_error', 'quality_pending', 'duplicate_runtime']) {
    assert.equal(candidateDecodeLabel({ ...row, screen_status }), '—');
  }
  assert.equal(candidateDecodeLabel({ ...row, screen_status: 'tier1_only', tier1_decode_tok_s: 20 }), '20.0 tok/s (Tier 1)');
  assert.equal(candidateDecodeLabel({ ...row, screen_status: 'certified', decode_tok_s: 30 }), '30.0 tok/s');
});

const clientTiming = {
  kind: 'historical_measured', unit: 'ms', timing_source: 'client_stream_first_token',
  boundary: 'client_request_to_first_token',
};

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

  const defaultSpecArt = buildCockpitArtifact('intent_spec', null, null, null);
  assert.equal(defaultSpecArt.filename, 'bluezone-sm89-target-spec.md');

  const sparkSpecArt = buildCockpitArtifact(
    'intent_spec',
    {
      live_benchmark: {
        roofline: { hardware_profile: 'hw/dgx-spark', hardware_label: 'NVIDIA DGX Spark GB10' },
        series: [],
      },
      loops: { lab: { targets: [] } },
      cdr_waves: {
        waves: [],
        carryover_progression: [],
        active_profile: {
          target_profile: 'spark-gb10',
          model: HARDWARE_MODEL_PROFILES['spark-gb10'].model,
          source: 'fixture',
        },
      },
    },
    null,
    null,
  );
  assert.equal(sparkSpecArt.filename, 'spark-target-spec.md');
  assert.match(sparkSpecArt.content, /memory_pool: null/);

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

test('computeNormalizedRooflineGeometry places Decode on left ramp (I*<=1) and TTFT on right ceiling (I*>=1) strictly under y_roof', () => {
  assert.equal(rooflineRampPct(0), 0);
  assert.equal(rooflineRampPct(0.5), 50);
  assert.equal(rooflineRampPct(1.0), 100);
  assert.equal(rooflineRampPct(1.8), 100);

  const sampleSeries = [
    {
      cycle: 1,
      generation_label: 'Gen #25',
      tag: 'Baseline',
      task_id: 'stock-9048bad8-mxfp4-baseline',
      measured: true,
      guard_passed: true,
      dimensions: {
        decode: { pct: 15.6, raw_value: 8.52, raw_display: '8.5 tok/s', measured: true, guard_failed: false },
        ttft: { provenance: clientTiming, pct: 9.6, raw_value: 1062.76, raw_display: '1062.8 ms', measured: true, guard_failed: false },
        mem: { pct: 60, raw_value: 100.9, raw_display: '100.9 GiB', measured: true, guard_failed: false },
        quality: { pct: 100, raw_value: 1, raw_display: 'PASS', measured: true, guard_failed: false },
        p99: { pct: null, raw_value: null, raw_display: 'N/A', measured: false, guard_failed: false },
      },
    },
    {
      cycle: 2,
      generation_label: 'Gen #30',
      tag: 'Factory Opt',
      task_id: 'run1-7-sm121-iq2xs-e2e',
      measured: true,
      guard_passed: true,
      dimensions: {
        decode: { pct: 24.7, raw_value: 13.54, raw_display: '13.5 tok/s', measured: true, guard_failed: false },
        ttft: { provenance: clientTiming, pct: 8.1, raw_value: 1261.13, raw_display: '1261.1 ms', measured: true, guard_failed: false },
        mem: { pct: 100, raw_value: 88.4, raw_display: '88.4 GiB', measured: true, guard_failed: false },
        quality: { pct: 100, raw_value: 1, raw_display: 'PASS', measured: true, guard_failed: false },
        p99: { pct: null, raw_value: null, raw_display: 'N/A', measured: false, guard_failed: false },
      },
    },
  ];

  const geom = computeNormalizedRooflineGeometry(sampleSeries);
  assert.equal(geom.decodePoints.length, 2);
  assert.equal(geom.ttftPoints.length, 2);
  for (const pt of geom.decodePoints) {
    assert.ok(pt.normIntensity > 0 && pt.normIntensity <= 1.0, `Decode I* should be on left ramp: ${pt.normIntensity}`);
    assert.ok(pt.attainedPct <= pt.localRoofPct, `Decode point must stay under memory ramp: ${pt.attainedPct} <= ${pt.localRoofPct}`);
  }
  // IQ2_XS run has higher arithmetic intensity than MXFP4 baseline
  assert.ok(geom.decodePoints[1].normIntensity > geom.decodePoints[0].normIntensity);
  for (const pt of geom.ttftPoints) {
    assert.ok(pt.normIntensity >= 1.0 && pt.normIntensity <= 2.0, `TTFT I* should be on right ceiling: ${pt.normIntensity}`);
    assert.equal(pt.localRoofPct, 100.0);
    assert.ok(pt.attainedPct <= pt.localRoofPct);
  }
});

test('computeDualLogLogRoofline satisfies Figure 1 invariants (Throughput below roof, TTFT above lower bound, matched arrows only, Pareto frontier)', () => {
  const series = [
    {
      cycle: 1,
      generation_label: 'Gen #25',
      tag: 'Baseline',
      task_id: 'stock-9048bad8-mxfp4-baseline',
      measured: true,
      guard_passed: true,
      dimensions: {
        decode: { pct: 15.6, raw_value: 8.52, raw_display: '8.5 tok/s', measured: true, guard_failed: false },
        ttft: { provenance: clientTiming, pct: 9.6, raw_value: 1062.76, raw_display: '1062.8 ms', measured: true, guard_failed: false },
        mem: { pct: 60, raw_value: 100.9, raw_display: '100.9 GiB', measured: true, guard_failed: false },
        quality: { pct: 100, raw_value: 1, raw_display: 'PASS', measured: true, guard_failed: false },
        p99: { pct: null, raw_value: null, raw_display: 'N/A', measured: false, guard_failed: false },
      },
    },
    {
      cycle: 2,
      generation_label: 'Gen #28',
      tag: 'Baseline',
      task_id: 'stock-9048bad8-warmed-bench-iq2xs',
      measured: true,
      guard_passed: true,
      dimensions: {
        decode: { pct: 23.5, raw_value: 12.88, raw_display: '12.9 tok/s', measured: true, guard_failed: false },
        ttft: { provenance: clientTiming, pct: 7.9, raw_value: 1284.39, raw_display: '1284.4 ms', measured: true, guard_failed: false },
        mem: { pct: 100, raw_value: 88.5, raw_display: '88.5 GiB', measured: true, guard_failed: false },
        quality: { pct: 100, raw_value: 1, raw_display: 'PASS', measured: true, guard_failed: false },
        p99: { pct: null, raw_value: null, raw_display: 'N/A', measured: false, guard_failed: false },
      },
    },
    {
      cycle: 3,
      generation_label: 'Gen #30',
      tag: 'Factory Opt',
      task_id: 'run1-7-sm121-iq2xs-e2e',
      measured: true,
      guard_passed: true,
      dimensions: {
        decode: { pct: 24.7, raw_value: 13.54, raw_display: '13.5 tok/s', measured: true, guard_failed: false },
        ttft: { provenance: clientTiming, pct: 8.1, raw_value: 1261.13, raw_display: '1261.1 ms', measured: true, guard_failed: false },
        mem: { pct: 100, raw_value: 88.4, raw_display: '88.4 GiB', measured: true, guard_failed: false },
        quality: { pct: 100, raw_value: 1, raw_display: 'PASS', measured: true, guard_failed: false },
        p99: { pct: null, raw_value: null, raw_display: 'N/A', measured: false, guard_failed: false },
      },
    },
  ];

  const dual = computeDualLogLogRoofline(series);
  assert.equal(dual.points.length, 3);
  for (const pt of dual.points) {
    // Left Throughput Roofline invariant: feasible results lie BELOW red curve (R <= min(I/I*, 1))
    assert.ok(pt.decodeNormThr <= pt.decodeRoofThr + 1e-6, `Throughput must lie below roof: ${pt.decodeNormThr} <= ${pt.decodeRoofThr}`);
    // Right TTFT Lower Bound invariant: feasible results lie ABOVE blue curve (T >= max(1, 1/(I/I*)))
    assert.ok(pt.ttftNormLatency >= pt.ttftLowerBound - 1e-6, `TTFT must lie above lower bound: ${pt.ttftNormLatency} >= ${pt.ttftLowerBound}`);
  }
  // Matched arrows ONLY within same stratum (only iq2_xs has 2 points; mxfp4 has 1 -> 1 arrow total, never cross-stratum!)
  assert.equal(dual.matchedArrows.length, 1);
  assert.equal(dual.matchedArrows[0].stratum, 'iq2_xs');
  assert.equal(dual.matchedArrows[0].from.point.generation_label, 'Gen #28');
  assert.equal(dual.matchedArrows[0].to.point.generation_label, 'Gen #30');
  // Gen #30 dominates Gen #25 and Gen #28 (faster decode AND lower peak memory) -> Pareto frontier
  assert.equal(dual.points[2].isPareto, true);
  assert.equal(dual.points[0].isPareto, false);

  // NVIDIA Nsight Compute log10 decade scale invariants:
  // X in [0.01 .. 10] (Ridge = 1), Throughput Y in [1% (0.01) .. 100% (1)], TTFT Y in [1x .. 100x]
  assert.equal(dualLogX(0.01), DUAL_ROOFLINE_BOUNDS.plotLeft);
  assert.equal(dualLogX(10), DUAL_ROOFLINE_BOUNDS.plotRight);
  assert.equal(dualLogYThroughput(0.01), DUAL_ROOFLINE_BOUNDS.plotBottom);
  assert.equal(dualLogYThroughput(1), DUAL_ROOFLINE_BOUNDS.plotTop);
  assert.equal(dualLogYTtft(100), DUAL_ROOFLINE_BOUNDS.plotTop);
  assert.equal(dualLogYTtft(1), DUAL_ROOFLINE_BOUNDS.plotBottom);
  // 10% (0.1) sits at exact vertical midpoint of [1%, 100%] log10 decade axis
  assert.ok(
    Math.abs(dualLogYThroughput(0.1) - (DUAL_ROOFLINE_BOUNDS.plotTop + DUAL_ROOFLINE_BOUNDS.plotBottom) / 2) < 0.01,
  );
  // Red slope starts at exact bottom-left corner (0.01, 1%) -> Ridge (1, 100%)
  assert.ok(dual.thrRoofPath.startsWith(`M ${DUAL_ROOFLINE_BOUNDS.plotLeft} ${DUAL_ROOFLINE_BOUNDS.plotBottom}`));
  // Blue slope starts at exact top-left corner (0.01, 100x) -> Ridge (1, 1x)
  assert.ok(dual.ttftFloorPath.startsWith(`M ${DUAL_ROOFLINE_BOUNDS.plotLeft} ${DUAL_ROOFLINE_BOUNDS.plotTop}`));
});

test('resolveActiveHardwareProfile detects bluezone-sm89 + Granite vs spark-gb10 + MiMo with zero x86 CPU fallback', () => {
  const bluezoneSnap = {
    loops: { lab: { targets: [] } },
    live_benchmark: { series: [] },
    cdr_waves: {
      active_profile: {
        target_profile: 'bluezone-sm89',
        model: 'Granite-4.0-H-Tiny',
        source: 'wave:run5-intent-bigjump-64',
      },
      waves: [
        {
          wave_id: 'run5-intent-bigjump-64',
          label: 'Run 5 Big-Jump',
          objective: 'Granite-4.0-H-Tiny on bluezone-sm89',
          dimension_shape: '8x2x4',
          target_profile: 'bluezone-sm89',
          model: 'Granite-4.0-H-Tiny',
          parent_winner: 'c4_d1_r2',
          disjoint: true,
          tlc_passed: true,
          updated_at: 1796900000,
          updated_at_iso: '2026-12-10T10:00:00Z',
          files: ['wave-handoff.json'],
          stock_baseline_decode: 298.6,
          best_candidate_id: 'q2k_bigjump_winner',
          best_quant: 'Q2_K',
          best_decode_tok_s: 492.8,
          best_speedup_x: 1.6504,
          best_vram_mib: 6120,
          evaluated_count: 2,
          total_candidates: 2,
          pruned_count: 1,
          candidates: [],
          pruned_decisions: [],
        },
      ],
      carryover_progression: [],
      wave_count: 1,
    },
  };

  const resolvedBz = resolveActiveHardwareProfile(bluezoneSnap);
  assert.equal(resolvedBz.profile.id, 'bluezone-sm89');
  assert.equal(resolvedBz.profile.peakBandwidthGBs, 736.0);
  assert.equal(resolvedBz.profile.memoryCapValue, 16376);
  assert.equal(resolvedBz.profile.memoryCapUnit, 'MiB');
  assert.equal(resolvedBz.profile.memoryKind, 'discrete_vram');
  assert.match(resolvedBz.profile.hardwareLabel, /RTX 4080 SUPER/);
  assert.doesNotMatch(resolvedBz.profile.hardwareLabel, /184 GiB|x86/);

  const manualSpark = resolveActiveHardwareProfile(bluezoneSnap, 'spark-gb10');
  assert.equal(manualSpark.profile.id, 'spark-gb10');
  assert.equal(manualSpark.profile.peakBandwidthGBs, 273.0);
  assert.equal(manualSpark.profile.memoryCapValue, 108.0);
  assert.equal(manualSpark.profile.memoryCapUnit, 'GiB');

  // Spec artifact adapts to active hardware profile
  const specArt = buildCockpitArtifact('intent_spec', bluezoneSnap, null, null);
  assert.equal(specArt.filename, 'bluezone-sm89-target-spec.md');
  assert.match(specArt.content, /736 GB\/s GDDR6X/);
  assert.match(specArt.content, /16,376 MiB/);
});

test('computeWaveDualLogLogRoofline projects bluezone-sm89 Q4_K_M & Q2_K waves under precision-specific ceilings', () => {
  const waves = [
    {
      wave_id: 'run5-intent-bigjump-64',
      label: 'Run 5 Big-Jump',
      objective: 'Maximize decode on bluezone-sm89',
      dimension_shape: '8x2x4',
      target_profile: 'bluezone-sm89',
      model: 'Granite-4.0-H-Tiny',
      parent_winner: 'run4_winner',
      disjoint: true,
      tlc_passed: true,
      updated_at: 1796900000,
      updated_at_iso: '2026-12-10T10:00:00Z',
      files: ['bigjump-cert10-leaderboard.json'],
      stock_baseline_decode: 298.6,
      best_candidate_id: 'q2k_winner',
      best_quant: 'Q2_K',
      best_decode_tok_s: 492.8,
      best_speedup_x: 1.6504,
      best_vram_mib: 6120,
      evaluated_count: 3,
      total_candidates: 3,
      pruned_count: 1,
      candidates: [
        {
          id: 'stock_q4km',
          benchmark_provenance: { kind: 'historical_measured', row: 0 },
          quant: 'Q4_K_M',
          control: true,
          evaluated: true,
          decode_tok_s: 298.6,
          ttft_ms: 44.6,
          ttft_provenance: clientTiming,
          vram_peak_mib: 7420,
          speedup_x: 1.0,
          ci95: [0.99, 1.01],
          comparison_baseline: 'GPU stock',
          comparison_text: '1.000x',
          parity: true,
          stage1: true,
          eligible: true,
          is_pareto: false,
          stack: { C: 'stock', D: 'Q4_K_M', R: 'stock' },
          source: 'bigjump-cert10-leaderboard.json',
        },
        {
          id: 'q4km_opt',
          stock_comparison: { candidate_id: 'stock_q4km', gpu: 0, decode_tok_s: 298.6, row: 0 },
          quant: 'Q4_K_M',
          control: false,
          evaluated: true,
          decode_tok_s: 325.2,
          ttft_ms: 43.1,
          ttft_provenance: clientTiming,
          vram_peak_mib: 7210,
          speedup_x: 1.089,
          ci95: [1.07, 1.11],
          comparison_baseline: 'GPU stock',
          comparison_text: '1.089x',
          parity: true,
          stage1: true,
          eligible: true,
          is_pareto: true,
          stack: { C: 'sm89_mma', D: 'Q4_K_M', R: 'graph_batch' },
          source: 'bigjump-cert10-leaderboard.json',
        },
        {
          id: 'q2k_winner',
          quant: 'Q2_K',
          control: false,
          evaluated: true,
          decode_tok_s: 492.8,
          ttft_ms: 46.2,
          ttft_provenance: clientTiming,
          vram_peak_mib: 6120,
          speedup_x: 1.6504,
          ci95: [1.62, 1.68],
          comparison_baseline: 'GPU stock',
          comparison_text: '1.650x',
          parity: true,
          stage1: true,
          eligible: true,
          is_pareto: true,
          stack: { C: 'sm89_mma', D: 'Q2_K', R: 'graph_batch' },
          source: 'bigjump-cert10-leaderboard.json',
        },
      ],
      pruned_decisions: [],
    },
  ];

  const geom = computeWaveDualLogLogRoofline(waves, HARDWARE_MODEL_PROFILES['bluezone-sm89']);
  assert.equal(geom.points.length, 3);
  for (const pt of geom.points) {
    assert.ok(pt.decodeNormThr <= pt.decodeRoofThr + 1e-6, `Wave throughput must lie below roof: ${pt.decodeNormThr} <= ${pt.decodeRoofThr}`);
    assert.ok(pt.ttftNormLatency >= pt.ttftLowerBound - 1e-6, `Wave TTFT must lie above lower bound: ${pt.ttftNormLatency} >= ${pt.ttftLowerBound}`);
    assert.ok(pt.impliedBandwidthGBs !== null && pt.impliedBandwidthGBs > 0 && pt.impliedBandwidthGBs < 736.0);
  }
  const q4Pt = geom.points.find((p) => p.candidate.id === 'q4km_opt');
  const q2Pt = geom.points.find((p) => p.candidate.id === 'q2k_winner');
  assert.equal(q4Pt.ceilingTokS, 1056.0);
  assert.equal(q2Pt.ceilingTokS, 1738.0);
  const profile = {
    counters: 'completed',
    measured_ai_ratio: 0.07123,
    context: { candidate_id: 'q2k_winner', target_profile: 'bluezone-sm89' },
  };
  q2Pt.candidate.kernel_profile = profile;
  q4Pt.candidate.kernel_profile = profile;
  const calibrated = computeWaveDualLogLogRoofline(waves, HARDWARE_MODEL_PROFILES['bluezone-sm89']);
  const measured = calibrated.points.filter((p) => p.decodeIntensitySource === 'measured');
  assert.equal(measured.length, 1);
  assert.equal(measured[0].decodeNormI, 0.07123);
  assert.equal(measured[0].ttftNormI, q2Pt.ttftNormI);
  profile.counters = 'partial';
  const partial = computeWaveDualLogLogRoofline(waves, HARDWARE_MODEL_PROFILES['bluezone-sm89']);
  assert.ok(partial.points.every((p) => p.decodeIntensitySource === 'modeled'));
  // Matched arrow exists within Q4_K_M (stock_q4km -> q4km_opt)
  assert.ok(geom.matchedArrows.some((a) => a.from.candidate.id === 'stock_q4km' && a.to.candidate.id === 'q4km_opt'));
});

test('wave Roofline highlights the pooled per-quant memory frontier and deduplicates ties', () => {
  const candidate = (id, quant, vram, decode) => ({
    id, quant, evaluated: true, eligible: true, vram_peak_mib: vram, decode_tok_s: decode, ttft_ms: 95,
  });
  const scope = { target_profile: 'bluezone-sm89', model: 'Granite-4.0-H-Tiny' };
  const first = { ...scope, wave_id: 'earlier', candidates: [
    candidate('efficient', 'Q2_K', 3000, 450),
    candidate('dominated', 'Q2_K', 3100, 430),
  ] };
  const latest = { ...scope, wave_id: 'later', candidates: [
    candidate('tied', 'Q2_K', 3000, 450),
    candidate('faster', 'Q2_K', 3500, 490),
    candidate('separate-quant', 'Q4_K_M', 3900, 410),
    candidate('missing-vram', 'Q2_K', null, 550),
  ] };
  const geometry = computeWaveDualLogLogRoofline([first, latest], HARDWARE_MODEL_PROFILES['bluezone-sm89']);
  assert.deepEqual(
    geometry.points.filter((point) => point.isPareto).map((point) => point.candidate.id),
    ['efficient', 'faster', 'separate-quant'],
  );
});

test('Roofline keeps missing, conflicting, and below-floor timing distinct', () => {
  const candidates = [
    { id: 'throughput-only', ttft_ms: null },
    { id: 'server-prompt', ttft_ms: 52, ttft_provenance: { ...clientTiming, timing_source: 'server_timings.prompt_ms' } },
    { id: 'below-modeled-floor', ttft_ms: 16, ttft_provenance: clientTiming },
  ].map((row) => ({ quant: 'Q2_K', evaluated: true, eligible: true, decode_tok_s: 400, vram_peak_mib: null, ...row }));
  const { points } = computeWaveDualLogLogRoofline([{
    wave_id: 'provenance-fixture', target_profile: 'bluezone-sm89', model: 'Granite-4.0-H-Tiny', candidates,
  }], HARDWARE_MODEL_PROFILES['bluezone-sm89']);
  assert.deepEqual(points.map((point) => point.ttftNormLatency), [null, null, 0.5]);
  assert.deepEqual(points.map((point) => point.ttftY), [null, null, DUAL_ROOFLINE_BOUNDS.plotBottom]);
});

test('buildContinuousRunSchedule anchors iteration 1 to baseline and sets parent_winner=latest on 2..K (Issue #258)', () => {
  const sched = buildContinuousRunSchedule({
    iterationsK: 8,
    deliveriesPerRun: 32,
    carryOverBest: true,
    initialParentWinner: null,
  });
  assert.equal(sched.length, 8);
  assert.equal(sched[0].iteration, 1);
  assert.equal(sched[0].parentWinner, null);
  assert.equal(sched[0].cumulativeDeliveries, 32);
  for (let i = 1; i < 8; i += 1) {
    assert.equal(sched[i].iteration, i + 1);
    assert.equal(sched[i].parentWinner, 'latest');
    assert.equal(sched[i].cumulativeDeliveries, (i + 1) * 32);
  }

  // Clamps iterations into [1, 20]
  assert.equal(buildContinuousRunSchedule({ iterationsK: 99, deliveriesPerRun: 32, carryOverBest: true }).length, 20);
  assert.equal(buildContinuousRunSchedule({ iterationsK: 0, deliveriesPerRun: 32, carryOverBest: false }).length, 1);
});

test('buildHillClimbTrajectory tracks cumulative deliveries, decode deltas, Pareto VRAM gain, CC actions & IR links (Issue #258)', () => {
  const waves = [
    {
      wave_id: 'run5-1-baseline-climb',
      label: 'Run 5.1',
      campaign_group: 'run5-hillclimb',
      objective: 'Baseline hill-climb',
      dimension_shape: '4 × 4 × 4 = 64',
      target_profile: 'bluezone-sm89',
      model: 'Granite-4.0-H-Tiny',
      parent_winner: null,
      disjoint: true,
      tlc_passed: true,
      updated_at: 1797013000,
      updated_at_iso: '2026-12-11T13:00:00Z',
      files: ['wave-handoff.json', 'scheduler_dag_ir.json'],
      stock_baseline_decode: 298.6,
      stock_baseline_vram_mib: 4893,
      best_candidate_id: 'w51_best',
      best_quant: 'Q2_K',
      best_decode_tok_s: 340.0,
      best_speedup_x: 1.1386,
      best_vram_mib: 3325,
      planned_deliveries: 64,
      evaluated_count: 64,
      total_candidates: 64,
      pruned_count: 8,
      cc_actions: [{ cc: 'backend.build_moe_fuser', version: '1.0.0', role: 'Build', action: 'create' }],
      ir_artifacts: [{ name: 'scheduler_dag_ir.json', kind: 'ir', label: 'DAG IR' }],
      report_artifacts: [{ name: 'Run_5_1_to_5_4_Engineering_Report.html', kind: 'html', label: 'Engineering Report (HTML)', scope: 'campaign' }],
      candidates: [],
      pruned_decisions: [],
    },
    {
      wave_id: 'run5-2-bigjump-blocks',
      label: 'Run 5.2',
      campaign_group: 'run5-hillclimb',
      objective: 'Big-Jump MoE + Mamba2',
      dimension_shape: '5 × 4 × 4 = 80',
      target_profile: 'bluezone-sm89',
      model: 'Granite-4.0-H-Tiny',
      parent_winner: 'w51_best',
      disjoint: true,
      tlc_passed: true,
      updated_at: 1797014000,
      updated_at_iso: '2026-12-11T13:15:00Z',
      files: ['wave-handoff.json', 'scheduler_dag_ir.json'],
      stock_baseline_decode: 298.6,
      stock_baseline_vram_mib: 4893,
      best_candidate_id: 'w52_bigjump',
      best_quant: 'Q2_K',
      best_decode_tok_s: 492.8,
      best_speedup_x: 1.6504,
      best_vram_mib: 3111,
      planned_deliveries: 64,
      evaluated_count: 64,
      total_candidates: 64,
      pruned_count: 16,
      cc_actions: [{ cc: 'backend.build_moe_fuser', version: '1.1.0', role: 'Build', action: 'upgrade' }],
      ir_artifacts: [{ name: 'scheduler_dag_ir.json', kind: 'ir', label: 'DAG IR' }],
      report_artifacts: [{ name: 'Run_5_1_to_5_4_Engineering_Report.html', kind: 'html', label: 'Engineering Report (HTML)', scope: 'campaign' }],
      candidates: [],
      pruned_decisions: [],
    },
  ];

  const traj = buildHillClimbTrajectory(waves, HARDWARE_MODEL_PROFILES['bluezone-sm89']);
  assert.equal(traj.points.length, 2);
  assert.equal(traj.points[0].shortTag, 'Run 5.1');
  assert.equal(traj.points[1].shortTag, 'Run 5.2');
  assert.equal(traj.totalCumulativeDeliveries, 128);
  assert.equal(traj.peakDecodeTokS, 492.8);
  assert.equal(traj.totalDecodeGainTokS, 152.8);
  assert.equal(traj.points[1].deltaDecodeTokS, 152.8);
  assert.equal(traj.points[1].paretoVramGainMib, 1782);
  assert.equal(traj.points[0].ccActions[0].action, 'create');
  assert.equal(traj.points[1].ccActions[0].action, 'upgrade');
  assert.equal(traj.points[1].reportArtifacts[0].kind, 'html');
});

test('issues #453, #459, #471: human-readable IDs, TaskGraph layout, default profile, and primary model ordering', () => {
  assert.equal(
    formatHumanCampaignLabel({
      campaign_id: 'crun-04db60dd2349',
      model_id: 'ibm-granite/granite-4.0-h-tiny',
      current_iteration: 1,
      iterations_k: 3,
      dimension_shape: { C: 4, D: 1, R: 2 },
      deliveries_per_run: 16,
    }),
    'Granite-4.0-H-Tiny · Iter 1/3 · 4×1×2 · 16 deliveries',
  );

  assert.equal(
    formatHumanMachineId('gui-wave-crun-04db60dd2349-iter1-batch2-plan-20261216T102416Z-ea5af8', {
      model: 'Granite-4.0-H-Tiny',
      kind: 'plan',
    }),
    'Granite-4.0-H-Tiny · Iter 1 · Batch 2 · Plan · Dec 16 10:24',
  );

  assert.equal(
    formatHumanLabRequestLabel({ request_id: 'labreq-858c2a11223344', task_id: null, package_id: null }),
    'Lab Verification #858c2a',
  );

  assert.equal(
    formatHumanWaveLabel({
      wave_id: 'gui-wave-crun-04db60dd2349-iter1',
      model: 'Granite-4.0-H-Tiny',
      dimension_shape: '4×1×2',
      planned_deliveries: 16,
    }),
    'Granite-4.0-H-Tiny · Iter 1 · 4×1×2 · 16 deliveries',
  );

  const layout = layoutTaskGraphNodes({
    source: 'planner_handoff',
    plan_id: 'plan-1',
    task_id: 'task-1',
    schema: 'factory.taskgraph/1',
    node_count: 4,
    nodes: [
      { node_id: 'inspect_engine', kind: 'inspect', title: 'Inspect', state: 'done', depends_on: [] },
      { node_id: 'integrate_moe', kind: 'integrate', title: 'MoE', state: 'proposed', depends_on: ['inspect_engine'] },
      { node_id: 'integrate_ssm', kind: 'integrate', title: 'SSM', state: 'proposed', depends_on: ['inspect_engine'] },
      { node_id: 'deliver_1', kind: 'deliver', title: 'Deliver', state: 'proposed', depends_on: ['integrate_moe', 'integrate_ssm'] },
    ],
  });
  assert.equal(layout.nodes.length, 4);
  assert.equal(layout.edges.length, 4);
  const byId = Object.fromEntries(layout.nodes.map((n) => [n.node.node_id, n]));
  assert.equal(byId.inspect_engine.layer, 0);
  assert.equal(byId.integrate_moe.layer, 1);
  assert.equal(byId.integrate_ssm.layer, 1);
  assert.equal(byId.deliver_1.layer, 2);
  assert.ok(byId.deliver_1.x > byId.integrate_moe.x);

  // Clean-checkout empty snapshot defaults to bluezone-sm89 (#459)
  assert.equal(resolveActiveHardwareProfile(null).profile.id, 'bluezone-sm89');

  // Primary model ordering puts IBM Granite-4.0-H-Tiny ahead of 350M draft models (#471)
  const sortedBz = sortModelsForTargetProfile(
    [
      { model_id: 'model/granite-4.0-h-350m', label: 'Granite 4.0 H 350m', architecture: 'hybrid', source: 'local_gguf', compatible_targets: ['bluezone-sm89'], packs: [] },
      { model_id: 'model/lfm2.5-350m', label: 'LFM2.5 350M', architecture: 'hybrid', source: 'local_gguf', compatible_targets: ['bluezone-sm89'], packs: [] },
      { model_id: 'model/granite-4.0-h-tiny', label: 'IBM Granite-4.0-H-Tiny', architecture: 'hybrid-moe', source: 'pack_catalog', compatible_targets: ['bluezone-sm89'], packs: [] },
      { model_id: 'model/lfm2.5-24b-a2b', label: 'LFM2.5-24B-A2B', architecture: 'hybrid-moe', source: 'pack_catalog', compatible_targets: ['bluezone-sm89'], packs: [] },
    ],
    'bluezone-sm89',
  );
  assert.equal(sortedBz[0].model_id, 'model/granite-4.0-h-tiny');
  assert.equal(sortedBz[1].model_id, 'model/lfm2.5-24b-a2b');
  assert.equal(sortedBz.at(-1).model_id, 'model/lfm2.5-350m');
});

test('issue #477: Simple 3-Step Optimize My Model routes, chat intent intake, clarification, progress, and results', () => {
  assert.equal(optimizeHref(), '#factory/optimize');
  assert.deepEqual(readFactoryEntry('#factory/optimize'), { view: 'optimize' });
  assert.deepEqual(readFactoryLocation('', '/optimize', ''), { view: 'optimize' });

  const catalog = [
    { model_id: 'model/granite-4.0-h-350m', label: 'Granite 4.0 H 350m', architecture: 'hybrid', source: 'local_gguf', compatible_targets: ['bluezone-sm89'], packs: [] },
    { model_id: 'model/granite-4.0-h-tiny', label: 'IBM Granite-4.0-H-Tiny', architecture: 'hybrid-moe', source: 'pack_catalog', compatible_targets: ['bluezone-sm89'], packs: [] },
    { model_id: 'model/lfm2.5-24b-a2b', label: 'LFM2.5-24B-A2B', architecture: 'hybrid-moe', source: 'pack_catalog', compatible_targets: ['bluezone-sm89'], packs: [] },
  ];

  const initial = defaultSimplePlan(catalog, 'bluezone-sm89');
  assert.equal(initial.modelId, 'model/granite-4.0-h-tiny');
  assert.equal(initial.targetProfile, 'bluezone-sm89');

  const clear = parseOptimizeChatMessage('Speed up LFM2.5-24B on Bluezone without losing accuracy, I have 45 minutes', catalog, initial);
  assert.equal(clear.needsClarification, false);
  assert.equal(clear.plan.modelId, 'model/lfm2.5-24b-a2b');
  assert.equal(clear.plan.budgetId, 'balanced');

  const ambiguous = parseOptimizeChatMessage('Optimize with Q4_K_M and Q2_K on Bluezone', catalog, initial);
  assert.equal(ambiguous.needsClarification, true);
  assert.ok((ambiguous.clarificationChoices?.length ?? 0) >= 2);

  const testingProg = deriveSimpleProgressState({
    campaign_id: 'crun-1',
    status: 'running',
    current_iteration: 1,
    iterations_k: 2,
    batch_progress: { planning_batch_current: 1, planning_batch_total: 2, active_parallel_builders: 0, build_completed: 2, build_total: 4, warm_build_cache_hits: 0, tier1_completed: 3, tier1_total: 8, tier2_completed: 1, tier2_total: 8, stage_label: 'Lab' },
  });
  assert.equal(testingProg.stage, 'testing');
  assert.equal(testingProg.activeStepIndex, 2);

  const res = extractBestSimpleResult(
    {
      cdr_waves: {
        waves: [
          {
            wave_id: 'w1',
            target_profile: 'bluezone-sm89',
            model: 'IBM Granite-4.0-H-Tiny',
            stock_baseline_decode: 298.6,
            best_decode_tok_s: 492.8,
            best_speedup_x: 1.65,
            best_candidate_id: 'cand-1',
            candidates: [{ id: 'cand-1', decode_tok_s: 492.8, parity: true, stage1: true }],
          },
        ],
      },
    },
    'bluezone-sm89',
  );
  assert.ok(res);
  assert.equal(res.beforeTokS, 298.6);
  assert.equal(res.afterTokS, 492.8);
  assert.equal(res.speedupX, 1.65);
  assert.equal(res.parityVerified, true);
});

test('issue #478: default landing route supports ?view=cockpit escape hatch and recent simple improvements', () => {
  assert.equal(readFactoryLocation('', '/', ''), undefined);
  assert.deepEqual(readFactoryLocation('', '/', '?view=cockpit'), { view: 'cockpit', loop: 'overview' });
  assert.deepEqual(readFactoryLocation('', '/', '?view=cockpit&loop=factory&sub=intent'), {
    view: 'cockpit',
    loop: 'factory',
    sub: 'intent',
  });
  assert.deepEqual(readFactoryLocation('', '/', '?loop=benchmark'), {
    view: 'cockpit',
    loop: 'benchmark',
  });
  assert.deepEqual(readFactoryLocation('', '/optimize', '?view=cockpit'), {
    view: 'cockpit',
    loop: 'overview',
  });
  assert.deepEqual(readFactoryLocation('', '/software-factory/cockpit', '?view=optimize'), {
    view: 'optimize',
  });

  const rows = extractRecentSimpleImprovements(
    {
      cdr_waves: {
        waves: [
          {
            wave_id: 'gui-wave-crun-old-iter1',
            target_profile: 'bluezone-sm89',
            model: 'IBM Granite-4.0-H-Tiny',
            stock_baseline_decode: 295.0,
            best_decode_tok_s: 450.0,
            best_speedup_x: 1.53,
            updated_at_iso: '2026-12-16T10:00:00Z',
            candidates: [{ id: 'c1', decode_tok_s: 450.0, parity: true, stage1: true }],
          },
          {
            wave_id: 'gui-wave-crun-new-iter1',
            target_profile: 'bluezone-sm89',
            model: 'LiquidAI LFM2.5-24B-A2B',
            stock_baseline_decode: 112.0,
            best_decode_tok_s: 168.0,
            best_speedup_x: 1.5,
            updated_at_iso: '2026-12-17T12:00:00Z',
            candidates: [{ id: 'c2', decode_tok_s: 168.0, parity: true, stage1: true }],
          },
        ],
      },
    },
    'bluezone-sm89',
  );
  assert.equal(rows.length, 2);
  assert.equal(rows[0].modelLabel, 'LiquidAI LFM2.5-24B-A2B');
  assert.equal(rows[1].modelLabel, 'IBM Granite-4.0-H-Tiny');
  assert.equal('wave_id' in rows[0], false);
});

test('non-Granite models (LFM2.5-24B-A2B, Qwen3-14B-Custom) remain visible on bluezone-sm89 when selected or in All scope', () => {
  const makeWave = (waveId, model, quant, decodeTokS) => ({
    wave_id: waveId,
    label: waveId,
    objective: `Optimize ${model} on bluezone-sm89`,
    dimension_shape: '4x2x2',
    target_profile: 'bluezone-sm89',
    model,
    parent_winner: null,
    disjoint: true,
    tlc_passed: true,
    updated_at: 1797100000,
    updated_at_iso: '2026-12-17T10:00:00Z',
    files: ['wave-handoff.json'],
    stock_baseline_decode: 200.0,
    best_candidate_id: `${waveId}_best`,
    best_quant: quant,
    best_decode_tok_s: decodeTokS,
    best_speedup_x: 1.25,
    best_vram_mib: 12800,
    evaluated_count: 1,
    total_candidates: 1,
    pruned_count: 0,
    candidates: [
      {
        id: `${waveId}_best`,
        quant,
        target_profile: 'bluezone-sm89',
        model,
        control: false,
        evaluated: true,
        decode_tok_s: decodeTokS,
        ttft_ms: 48.0,
        ttft_provenance: clientTiming,
        vram_peak_mib: 12800,
        speedup_x: 1.25,
        ci95: [1.2, 1.3],
        comparison_baseline: 'GPU stock',
        comparison_text: '1.250x',
        parity: true,
        stage1: true,
        eligible: true,
        is_pareto: true,
        stack: { C: 'fused_moe', D: quant, R: 'cuda_graph' },
        source: `${waveId}-leaderboard.json`,
      },
    ],
    pruned_decisions: [],
  });

  const lfmWave = makeWave('wave-lfm25-01', 'LFM2.5-24B-A2B', 'Q4_K_M', 284.5);
  const qwenWave = makeWave('wave-qwen3-01', 'Qwen3-14B-Custom', 'Q5_K_M', 72.4);
  const unknownWave = makeWave('wave-unknown-01', 'unknown', 'Q4_K_M', 999.0);

  const lfmOnlySnap = {
    loops: { lab: { targets: [] } },
    live_benchmark: { series: [] },
    cdr_waves: {
      active_profile: {
        target_profile: 'bluezone-sm89',
        model: 'LFM2.5-24B-A2B',
        source: 'wave:wave-lfm25-01',
      },
      waves: [lfmWave, unknownWave],
      carryover_progression: [],
    },
  };

  const resolvedLfm = resolveActiveHardwareProfile(lfmOnlySnap);
  assert.equal(resolvedLfm.hasBluezoneWaves, true);
  assert.equal(resolvedLfm.profile.id, 'bluezone-sm89');
  assert.equal(resolvedLfm.profile.model, 'LFM2.5-24B-A2B');
  assert.equal(matchesBenchmarkScope(lfmWave, resolvedLfm.profile), true);
  assert.equal(matchesBenchmarkScope({ target_profile: 'bluezone-sm89', model: 'model/lfm2.5-24b-a2b' }, resolvedLfm.profile), true);
  assert.equal(matchesBenchmarkScope(unknownWave, resolvedLfm.profile), false);
  assert.equal(matchesBenchmarkScope({ target_profile: 'bluezone-sm89', model: 'Different Granite Model' }, HARDWARE_MODEL_PROFILES['bluezone-sm89']), false);
  assert.equal(scopedWaveCandidates(lfmWave, resolvedLfm.profile).length, 1);

  const lfmGeom = computeWaveDualLogLogRoofline(lfmOnlySnap.cdr_waves.waves, resolvedLfm.profile);
  assert.equal(lfmGeom.points.length, 1);
  assert.equal(lfmGeom.points[0].candidate.id, 'wave-lfm25-01_best');
  assert.ok(lfmGeom.points[0].ceilingTokS > 0 && Number.isFinite(lfmGeom.points[0].ceilingTokS));

  const lfmTraj = buildHillClimbTrajectory(lfmOnlySnap.cdr_waves.waves, resolvedLfm.profile);
  assert.equal(lfmTraj.points.length, 1);
  assert.equal(lfmTraj.points[0].model, 'LFM2.5-24B-A2B');

  // Even without active_profile hint, a custom registered model on bluezone-sm89 must stay visible
  const qwenNoHintSnap = {
    loops: { lab: { targets: [] } },
    live_benchmark: { series: [] },
    cdr_waves: {
      active_profile: null,
      waves: [qwenWave],
      carryover_progression: [],
    },
  };
  const resolvedQwen = resolveActiveHardwareProfile(qwenNoHintSnap);
  assert.equal(resolvedQwen.hasBluezoneWaves, true);
  assert.equal(resolvedQwen.profile.id, 'bluezone-sm89');
  assert.equal(resolvedQwen.profile.model, 'Qwen3-14B-Custom');
  assert.equal(scopedWaveCandidates(qwenWave, resolvedQwen.profile).length, 1);
  const qwenGeom = computeWaveDualLogLogRoofline([qwenWave], resolvedQwen.profile);
  assert.equal(qwenGeom.points.length, 1);
  assert.equal(qwenGeom.points[0].quantKey, 'Q5_K_M');

  // Selecting All/Any scope includes both LFM2.5 and custom Qwen3 while excluding unknown
  const mixedSnap = {
    loops: { lab: { targets: [] } },
    live_benchmark: { series: [] },
    cdr_waves: {
      active_profile: {
        target_profile: 'bluezone-sm89',
        model: 'Granite-4.0-H-Tiny',
        source: 'wave:granite',
      },
      waves: [lfmWave, qwenWave, unknownWave],
      carryover_progression: [],
    },
  };
  const resolvedAll = resolveActiveHardwareProfile(mixedSnap, 'bluezone-sm89', { modelOverride: '*' });
  assert.equal(matchesBenchmarkScope(lfmWave, resolvedAll.profile), true);
  assert.equal(matchesBenchmarkScope(qwenWave, resolvedAll.profile), true);
  assert.equal(matchesBenchmarkScope(unknownWave, resolvedAll.profile), false);
  assert.equal(matchesBenchmarkScope(lfmWave, HARDWARE_MODEL_PROFILES['bluezone-sm89'], '*'), true);
  assert.equal(matchesBenchmarkScope(qwenWave, HARDWARE_MODEL_PROFILES['bluezone-sm89'], 'Qwen3-14B-Custom'), true);
  const allGeom = computeWaveDualLogLogRoofline(mixedSnap.cdr_waves.waves, resolvedAll.profile);
  assert.deepEqual(
    allGeom.points.map((p) => p.candidate.id),
    ['wave-lfm25-01_best', 'wave-qwen3-01_best'],
  );
});
