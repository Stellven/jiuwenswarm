import assert from 'node:assert/strict';
import test from 'node:test';

import {
  cockpitHref,
  readFactoryEntry,
} from '../node_modules/.cache/cockpit-trackb/softwareFactoryNav.mjs';
import {
  TRACK_B_DEMO_STAGE_MS,
  buildExecutiveSummary,
  buildInstantTrackBArtifact,
  buildInstantTrackBDemoRun,
  buildTrackBArtifactPayload,
  computeCartridgeBarPcts,
  computeRepoFactoryBenchmark,
  formatTrackBNavBadge,
  isTrackBRunActive,
  projectTrackBDemoProgress,
  resolveDefaultTrackBApiBase,
} from '../node_modules/.cache/cockpit-trackb/cockpit/trackB/trackBApi.mjs';

test('softwareFactoryNav routes track_b parallel cockpit tab cleanly without disturbing existing loops', () => {
  assert.equal(cockpitHref('track_b'), '#factory/cockpit?loop=track_b');
  assert.deepEqual(readFactoryEntry('#factory/cockpit?loop=track_b'), {
    view: 'cockpit',
    loop: 'track_b',
  });
  assert.deepEqual(readFactoryEntry('#software-factory/cockpit?loop=track_b'), {
    view: 'cockpit',
    loop: 'track_b',
  });
  // Existing fallback behavior stays intact
  assert.deepEqual(readFactoryEntry('#factory/cockpit?loop=unknown'), {
    view: 'cockpit',
    loop: 'overview',
  });
});

test('resolveDefaultTrackBApiBase adapts cleanly between local :5175 and Tailnet 100.95.174.50:19210', () => {
  assert.equal(
    resolveDefaultTrackBApiBase({
      locationLike: { protocol: 'http:', hostname: '100.95.174.50' },
    }),
    'http://100.95.174.50:18400',
  );
  assert.equal(
    resolveDefaultTrackBApiBase({
      locationLike: { protocol: 'http:', hostname: '127.0.0.1' },
    }),
    'http://127.0.0.1:18400',
  );
  assert.equal(
    resolveDefaultTrackBApiBase({
      envBase: 'http://100.95.174.50:18400/',
      locationLike: { protocol: 'http:', hostname: '127.0.0.1' },
    }),
    'http://100.95.174.50:18400',
  );
  assert.equal(
    resolveDefaultTrackBApiBase({
      storedBase: 'http://10.0.0.5:18401/',
      locationLike: { protocol: 'http:', hostname: '127.0.0.1' },
    }),
    'http://10.0.0.5:18401',
  );
});

test('Track B nav badge and artifact payload mapping work cleanly offline and online', () => {
  assert.equal(isTrackBRunActive('running'), true);
  assert.equal(isTrackBRunActive('queued_ssh'), true);
  assert.equal(isTrackBRunActive('completed'), false);
  assert.equal(isTrackBRunActive('failed'), false);

  assert.deepEqual(formatTrackBNavBadge([], false), { text: undefined, alert: false });
  assert.deepEqual(formatTrackBNavBadge([], true), { text: 'Ready', alert: false });
  assert.deepEqual(
    formatTrackBNavBadge([{ status: 'running' }, { status: 'queued_ssh' }, { status: 'completed' }], true),
    { text: '2 Live', alert: false },
  );

  const payload = buildTrackBArtifactPayload({
    run_id: 'par1-11b653',
    filename: 'report.md',
    schema_id: 'text/markdown',
    sha256: 'abc123',
    size_bytes: 42,
    content: '# Report',
  });
  assert.equal(payload.kind, 'track_b_artifact');
  assert.equal(payload.filename, 'report.md');
  assert.equal(payload.sha256, 'sha256:abc123');

  const bars = computeCartridgeBarPcts(2640.77, 33.74, 4.62);
  assert.equal(bars.coldPct, 100);
  assert.ok(bars.warmPct >= 2 && bars.warmPct < 10);
  assert.ok(bars.restorePct >= 1 && bars.restorePct < 5);
  assert.deepEqual(computeCartridgeBarPcts(null, null, null), {
    coldPct: 0,
    warmPct: 0,
    restorePct: 0,
  });

  const exec = buildExecutiveSummary({
    run_id: 'par1-11b653',
    outcome: 'completed',
    suite_a_results: [
      { id: 'p1', client_ttft_ms: 155, total_ms: 1200, tokens_generated: 42, decode_tokens_per_second: 36.0 },
      { id: 'p2', client_ttft_ms: 200, total_ms: 1800, tokens_generated: 64, decode_tokens_per_second: 38.0 },
    ],
    cartridge_benchmark: {
      cold_ttft_ms: 2377.92,
      warm_ttft_ms: 36.97,
      restore_ms: 4.2,
      warm_e2e_incl_restore_ms: 41.17,
      cold_total_ms: 4500,
      warm_total_incl_restore_ms: 1900,
      output_exact_match: true,
    },
    guards: {
      peak_rss_gib: 1.88,
      max_rss_gib: 12.0,
      rss_guard_passed: true,
      deterministic_parity: 'PASS',
    },
  });
  assert.ok(exec.e2eTtftReductionPct > 95);
  assert.ok(exec.wallReductionPct > 50);
  assert.ok(exec.memoryHeadroomPct > 80);
  assert.ok(exec.baselineEffectiveTps > 10 && exec.currentEffectiveTps > exec.baselineEffectiveTps);
  assert.ok(exec.effectiveTpsGainPct > 100);
  assert.ok(exec.decodeJitterPct >= 0 && exec.decodeJitterPct < 5);
  assert.equal(exec.decodeMaxTps, 38.0);
  assert.equal(exec.currentWinsCount, 4);
});

test('buildInstantTrackBDemoRun immediately produces all 5 completed stages and benchmarking results without waiting', () => {
  const { run, events } = buildInstantTrackBDemoRun({
    repoUrl: 'https://github.com/Eriskii/erisinky',
    synthesisMode: 'guided_x86',
    modelFilename: 'Qwen2.5-1.5B-Instruct-Q4_K_M.gguf',
    useCachedRepo: true,
    templateRun: null,
  });

  assert.equal(run.status, 'completed');
  assert.equal(run.outcome, 'completed');
  assert.equal(run.current_stage, 's5_remote_ssh');
  assert.equal(run.stages.length, 5);
  assert.deepEqual(
    run.stages.map((s) => s.stage_id),
    ['s1_ingest', 's2_blueprint', 's3_synthesize', 's4_seal', 's5_remote_ssh'],
  );
  assert.ok(run.stages.every((s) => s.status === 'completed'));
  assert.ok(run.report && run.report.metrics.decode_tokens_per_second > 30);
  assert.ok(run.report.cartridge_benchmark.speedup_e2e_incl_restore > 40);
  assert.equal(run.report.guards.deterministic_parity, 'PASS');
  assert.equal(events.length, 5);

  const md = buildInstantTrackBArtifact(run, 'report.md');
  assert.equal(md.filename, 'report.md');
  assert.match(md.content, /Decode Throughput/);

  // Uniform-pace progression across all 5 stages -> zero pending report at completion
  const midStage3 = projectTrackBDemoProgress(run, events, TRACK_B_DEMO_STAGE_MS * 2.5, TRACK_B_DEMO_STAGE_MS);
  assert.equal(midStage3.finished, false);
  assert.equal(midStage3.run.status, 'running');
  assert.equal(midStage3.run.current_stage, 's3_synthesize');
  assert.equal(midStage3.run.stages[0].status, 'completed');
  assert.equal(midStage3.run.stages[1].status, 'completed');
  assert.equal(midStage3.run.stages[2].status, 'running');
  assert.equal(midStage3.run.stages[2].progress_pct, 50);
  assert.equal(midStage3.run.stages[3].status, 'pending');
  assert.ok(midStage3.run.gap_matrix !== null);
  assert.equal(midStage3.run.report, null);

  const done = projectTrackBDemoProgress(run, events, TRACK_B_DEMO_STAGE_MS * 5, TRACK_B_DEMO_STAGE_MS);
  assert.equal(done.finished, true);
  assert.equal(done.run.status, 'completed');
  assert.ok(done.run.stages.every((s) => s.status === 'completed' && s.progress_pct === 100));
  assert.ok(done.run.report && done.run.report.metrics.decode_tokens_per_second > 30);
});

test('Cockpit benchmark excludes explicit demos with synthesized or copied metrics', () => {
  const options = { repoUrl: '', synthesisMode: 'fixture', modelFilename: '', useCachedRepo: true };
  const synthetic = buildInstantTrackBDemoRun(options).run;
  const copied = buildInstantTrackBDemoRun({ ...options, templateRun: { ...synthetic, demo: undefined } }).run;
  assert.equal(computeRepoFactoryBenchmark([synthetic, copied]).completedCount, 0);
  assert.equal(computeRepoFactoryBenchmark([synthetic, copied]).latest, null);
  const runningDemo = { ...synthetic, status: 'running' };
  assert.equal(computeRepoFactoryBenchmark([runningDemo]).activeRunning, false);
  assert.equal(formatTrackBNavBadge([runningDemo], true).text, 'Ready');
});
