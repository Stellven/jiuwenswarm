import assert from 'node:assert/strict';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import esbuild from 'esbuild';
import React, { act } from 'react';
import { createRoot } from 'react-dom/client';
import { JSDOM } from 'jsdom';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, '..');
const cacheDir = path.join(frontendDir, 'node_modules', '.cache', 'cockpit-live-benchmark-scope');

await esbuild.build({
  entryPoints: [
    path.join(frontendDir, 'src/features/factoryRuns/cockpit/LiveBenchmarkingPage.tsx'),
    path.join(frontendDir, 'src/features/factoryRuns/cockpit/cockpitModel.ts'),
  ],
  bundle: true,
  splitting: true,
  packages: 'external',
  platform: 'node',
  format: 'esm',
  outExtension: { '.js': '.mjs' },
  outdir: cacheDir,
  define: { 'import.meta.env': '{}' },
});

const dom = new JSDOM('<div id="root"></div>', { url: 'http://localhost:5175/' });
if (!dom.window.SVGElement.prototype.getBBox) {
  dom.window.SVGElement.prototype.getBBox = function () {
    return {
      x: Number(this.getAttribute?.('x') || 0),
      y: Number(this.getAttribute?.('y') || 0),
      width: 96,
      height: 14,
    };
  };
}
for (const axis of ['x', 'y']) {
  if (!Object.getOwnPropertyDescriptor(dom.window.SVGElement.prototype, axis)) {
    Object.defineProperty(dom.window.SVGElement.prototype, axis, {
      get() {
        const value = Number(this.getAttribute?.(axis) || 0);
        return { baseVal: { getItem: () => ({ value }) } };
      },
    });
  }
}
Object.assign(globalThis, {
  window: dom.window,
  document: dom.window.document,
  HTMLElement: dom.window.HTMLElement,
  SVGElement: dom.window.SVGElement,
  Event: dom.window.Event,
  IS_REACT_ACT_ENVIRONMENT: true,
});

const catalogFixture = {
  schema: 'factory.model-catalog/1',
  generated_at_iso: '2026-12-17T10:00:00Z',
  targets: [
    {
      target_profile: 'bluezone-sm89',
      label: 'Bluezone sm_89',
      short_name: 'BLUEZONE sm_89',
      vram_cap_gb: 16,
      peak_bandwidth_gbs: 736,
    },
  ],
  models: [
    {
      model_id: 'model/granite-4.0-h-tiny',
      label: 'Granite-4.0-H-Tiny',
      architecture: 'hybrid-moe',
      source: 'local_gguf',
      vram_gb: 4.2,
      compatible_targets: ['bluezone-sm89'],
      packs: [],
    },
    {
      model_id: 'model/lfm2.5-24b-a2b',
      label: 'LFM2.5-24B-A2B',
      architecture: 'hybrid-moe',
      source: 'local_gguf',
      vram_gb: 14.2,
      compatible_targets: ['bluezone-sm89'],
      packs: [],
    },
    {
      model_id: 'model/qwen3-14b-custom',
      label: 'Qwen3-14B-Custom',
      architecture: 'dense',
      source: 'registered_gguf',
      vram_gb: 9.2,
      compatible_targets: ['bluezone-sm89'],
      packs: [],
    },
  ],
};

globalThis.fetch = async (input) => {
  const url = String(input);
  if (url.includes('/api/factory/cockpit/models')) {
    return {
      ok: true,
      status: 200,
      json: async () => catalogFixture,
      text: async () => JSON.stringify(catalogFixture),
    };
  }
  return {
    ok: false,
    status: 404,
    json: async () => ({ detail: 'not found' }),
    text: async () => 'not found',
  };
};

const { LiveBenchmarkingPage } = await import(pathToFileURL(path.join(cacheDir, 'LiveBenchmarkingPage.mjs')).href);
const { resolveActiveHardwareProfile } = await import(pathToFileURL(path.join(cacheDir, 'cockpitModel.mjs')).href);

const clientTiming = {
  kind: 'historical_measured',
  unit: 'ms',
  timing_source: 'client_stream_first_token',
  boundary: 'client_request_to_first_token',
};

function makeWave(waveId, model, quant, decodeTokS) {
  return {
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
    best_speedup_x: 1.42,
    best_vram_mib: 12400,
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
        ttft_ms: 46.5,
        ttft_provenance: clientTiming,
        vram_peak_mib: 12400,
        speedup_x: 1.42,
        ci95: [1.38, 1.46],
        comparison_baseline: 'GPU stock',
        comparison_text: '1.420x',
        parity: true,
        stage1: true,
        eligible: true,
        is_pareto: true,
        stack: { C: 'moe_fuse', D: quant, R: 'cuda_graph' },
        source: `${waveId}-leaderboard.json`,
      },
    ],
    pruned_decisions: [],
  };
}

function makeSnapshot(waves, activeModel) {
  return {
    schema: 'factory.cockpit-snapshot/1',
    generated_at: 1797100000,
    generated_at_iso: '2026-12-17T10:00:00Z',
    kpi: {
      ie_per_hour: {
        window_1h: { ie_per_hour: 0 },
        window_24h: { ie_per_hour: 0 },
        total: { delivered_count: 1, reported_count: 1, valid_count: 1, winning_count: 1 },
        multi_delivery_runs: 1,
      },
      factory: { status: 'live', active_intents: 0, active_plans: 0, active_schedulers: 0, total_runs: 1, delivery_count: 1, sealed_release_count: 1, tlc_pass_rate: 1 },
      lab: { status: 'live', queue_depth: 0, running_count: 0, reported_valid_count: 1, online_devices: 2, diagnosis_requests: 0 },
      rsi: { status: 'live', autonomy_level: 'A0', mode: 'Manual', pending_approvals: 0, codex_tokens_remaining: null, diagnosis_count: 0 },
    },
    live_benchmark: { series: [], in_flight_count: 0, roofline: {} },
    loops: {
      factory: { status: 'live', source: 'local', degraded_reason: null, summary: {}, intents: [], plans: [], scheduler_runs: [] },
      lab: { status: 'live', source: 'local', degraded_reason: null, summary: {}, targets: [{ target_id: 'bluezone', profile: 'bluezone-sm89', enabled: true }], requests: [] },
      rsi: { status: 'live', source: 'local', degraded_reason: null, operator_configured: false, summary: {}, report_handoffs: [], diagnoses: [] },
    },
    connections: [],
    deliveries: [],
    lineages: [],
    slots: [],
    cdr_waves: {
      active_profile: { target_profile: 'bluezone-sm89', model: activeModel, source: `wave:${waves[0].wave_id}` },
      waves,
      carryover_progression: [],
    },
  };
}

test('LiveBenchmarkingPage renders LFM2.5-24B-A2B and Qwen3-14B-Custom observations on bluezone-sm89 and lets operators switch models', async () => {
  const lfmWave = makeWave('wave-lfm25-live', 'LFM2.5-24B-A2B', 'Q4_K_M', 284.5);
  const qwenWave = makeWave('wave-qwen3-live', 'Qwen3-14B-Custom', 'Q5_K_M', 72.4);
  const snapshot = makeSnapshot([lfmWave, qwenWave], 'LFM2.5-24B-A2B');
  const resolvedHw = resolveActiveHardwareProfile(snapshot);

  const container = document.getElementById('root');
  const root = createRoot(container);

  await act(async () => {
    root.render(
      React.createElement(LiveBenchmarkingPage, {
        snapshot,
        focusDim: 'all',
        resolvedHw,
        onChangeProfile: () => {},
        selectedCycleIndex: null,
        onChangeFocusDim: () => {},
        onSelectCycle: () => {},
        onOpenArtifact: () => {},
      }),
    );
  });
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0));
  });

  const profileBtn = container.querySelector('[data-testid="factory-runs-benchmark-profile-bluezone-sm89"]');
  assert.ok(profileBtn, 'bluezone-sm89 profile button should render');
  assert.match(profileBtn.textContent ?? '', /LFM2\.5-24B-A2B/, 'profile button should reflect active LFM2.5 model instead of hardcoded Granite');

  const decodeCard = container.querySelector('[data-testid="scorecard-decode"]');
  assert.match(decodeCard?.textContent ?? '', /284\.50 tok\/s/, 'decode scorecard must show LFM2.5-24B-A2B throughput instead of hiding it');

  const thrSvg = container.querySelector('[data-testid="throughput-roofline-svg"]');
  assert.equal(thrSvg?.querySelectorAll('[data-roofline-marker]').length, 1, 'Roofline SVG must plot LFM2.5-24B-A2B candidate');

  const modelSelect = container.querySelector('[data-testid="factory-runs-benchmark-model-select"]');
  assert.ok(modelSelect, 'Model scope selector should render for multi-model switching');

  const nativeSelectSetter = Object.getOwnPropertyDescriptor(dom.window.HTMLSelectElement.prototype, 'value').set;
  await act(async () => {
    nativeSelectSetter.call(modelSelect, 'Qwen3-14B-Custom');
    modelSelect.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
  });

  assert.match(decodeCard?.textContent ?? '', /72\.40 tok\/s/, 'switching to Qwen3-14B-Custom must display its decode throughput');
  assert.match(container.textContent ?? '', /wave-qwen3-live_best/);

  await act(async () => {
    nativeSelectSetter.call(modelSelect, '*');
    modelSelect.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
  });
  assert.equal(thrSvg?.querySelectorAll('[data-roofline-marker]').length, 2, 'selecting All models must plot both LFM2.5 and Qwen3 candidates');

  await act(async () => {
    root.unmount();
  });
});
