import assert from 'node:assert/strict';
import path from 'node:path';
import test from 'node:test';
import { fileURLToPath, pathToFileURL } from 'node:url';
import esbuild from 'esbuild';
import React, { act } from 'react';
import { JSDOM } from 'jsdom';

const __dirname = path.dirname(fileURLToPath(import.meta.url));
const frontendDir = path.resolve(__dirname, '..');
const cacheDir = path.join(frontendDir, 'node_modules', '.cache', 'cockpit-general-ux');

await esbuild.build({
  entryPoints: [
    path.join(frontendDir, 'src/features/factoryRuns/cockpit/CdrWaveIntakeCard.tsx'),
    path.join(frontendDir, 'src/features/factoryRuns/cockpit/CdrMatrixInspectorPanel.tsx'),
    path.join(frontendDir, 'src/features/factoryRuns/cockpit/OptimizeMyModelView.tsx'),
    path.join(frontendDir, 'src/features/factoryRuns/cockpit/cockpitApi.ts'),
    path.join(frontendDir, 'src/features/factoryRuns/cockpit/cockpitModel.ts'),
  ],
  bundle: true,
  splitting: true,
  packages: 'external',
  platform: 'node',
  format: 'esm',
  outExtension: { '.js': '.mjs' },
  outdir: cacheDir,
  loader: { '.css': 'empty' },
  define: { 'import.meta.env': '{}' },
});

const dom = new JSDOM('<!doctype html><html><head></head><body><div id="root"></div></body></html>', {
  url: 'http://localhost:5175/software-factory',
});

Object.assign(globalThis, {
  window: dom.window,
  document: dom.window.document,
  HTMLElement: dom.window.HTMLElement,
  HTMLInputElement: dom.window.HTMLInputElement,
  HTMLTextAreaElement: dom.window.HTMLTextAreaElement,
  HTMLSelectElement: dom.window.HTMLSelectElement,
  SVGElement: dom.window.SVGElement,
  Event: dom.window.Event,
  MouseEvent: dom.window.MouseEvent,
  AbortController: globalThis.AbortController || dom.window.AbortController,
  IS_REACT_ACT_ENVIRONMENT: true,
});

// Provide deterministic clipboard & matchMedia stubs if missing in JSDOM
if (!dom.window.navigator.clipboard) {
  Object.defineProperty(dom.window.navigator, 'clipboard', {
    configurable: true,
    value: { writeText: async () => undefined },
  });
}

// Import react-dom/client AFTER window/document globals exist so ChangeEventPlugin detects native oninput support.
const { createRoot } = await import('react-dom/client');

const { CdrWaveIntakeCard } = await import(pathToFileURL(path.join(cacheDir, 'CdrWaveIntakeCard.mjs')).href);
const { CdrMatrixInspectorPanel } = await import(pathToFileURL(path.join(cacheDir, 'CdrMatrixInspectorPanel.mjs')).href);
const { OptimizeMyModelView } = await import(pathToFileURL(path.join(cacheDir, 'OptimizeMyModelView.mjs')).href);
const { cockpitApi, fetchCockpitPreflight, fetchWaveCandidates, fetchWaveMatrix } = await import(
  pathToFileURL(path.join(cacheDir, 'cockpitApi.mjs')).href
);
const { HARDWARE_MODEL_PROFILES } = await import(pathToFileURL(path.join(cacheDir, 'cockpitModel.mjs')).href);

function jsonResponse(payload, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: new Headers({ 'content-type': 'application/json' }),
    json: async () => payload,
    text: async () => JSON.stringify(payload),
  };
}

async function flushMicrotasks(rounds = 8) {
  for (let i = 0; i < rounds; i += 1) {
    await act(async () => {
      await new Promise((resolve) => setTimeout(resolve, 0));
    });
  }
}

function setControlValue(el, value) {
  const proto = el instanceof dom.window.HTMLTextAreaElement
    ? dom.window.HTMLTextAreaElement.prototype
    : el instanceof dom.window.HTMLSelectElement
      ? dom.window.HTMLSelectElement.prototype
      : dom.window.HTMLInputElement.prototype;
  const setter = Object.getOwnPropertyDescriptor(proto, 'value')?.set;
  assert.ok(setter, 'Expected native value setter for form element');
  setter.call(el, value);
  el.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
  el.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
}

const dynamicCatalogFixture = {
  schema: 'factory.model-catalog/1',
  generated_at_iso: '2026-12-17T12:00:00Z',
  supported_quants: ['Q4_K_M', 'Q5_K_M', 'Q6_K', 'Q8_0', 'IQ3_M', 'BF16', 'Q2_K'],
  supported_kv_caches: ['f16', 'bf16', 'q8_0', 'q5_1', 'q4_0', 'iq4_nl'],
  targets: [
    {
      target_profile: 'bluezone-sm89',
      label: 'Bluezone sm_89',
      short_name: 'BLUEZONE sm_89',
      vram_cap_gb: 16,
      peak_bandwidth_gbs: 736,
    },
    {
      target_profile: 'spark-gb10',
      label: 'Spark GB10',
      short_name: 'SPARK GB10',
      vram_cap_gb: 128,
      peak_bandwidth_gbs: 273,
    },
  ],
  models: [
    {
      model_id: 'model/granite-4.0-h-tiny',
      label: 'IBM Granite-4.0-H-Tiny',
      architecture: 'hybrid-moe',
      source: 'local_gguf',
      vram_gb: 4.2,
      compatible_targets: ['bluezone-sm89', 'spark-gb10'],
      packs: [{ pack_id: 'pack-granite-q4', label: 'Q4_K_M', quant: 'Q4_K_M', kv_cache: 'f16' }],
    },
    {
      model_id: 'model/qwen3-14b-custom',
      label: 'Qwen3-14B-Custom',
      architecture: 'dense',
      source: 'registered_gguf',
      vram_gb: 9.2,
      compatible_targets: ['bluezone-sm89', 'spark-gb10'],
      packs: [{ pack_id: 'pack-qwen3-q5', label: 'Q5_K_M', quant: 'Q5_K_M', kv_cache: 'bf16' }],
    },
  ],
};

const brokenPreflightFixture = {
  schema: 'factory.preflight/1',
  ok: false,
  status: 'action_required',
  platform: 'windows',
  checked_at: 1734430000,
  checked_at_iso: '2026-12-17T12:00:00Z',
  summary: 'Action required before running waves: Java runtime (JDK 11+); Model endpoint (OpenAI-compatible / Codex bridge).',
  blocking_issues: [],
  checks: [
    {
      id: 'java',
      label: 'Java runtime (JDK 11+)',
      ok: false,
      status: 'missing',
      required: true,
      path: null,
      source: 'none',
      summary: 'Java 11+ was not found on PATH, JAVA_HOME, or standard JDK directories.',
      remediation: 'Install Java 17+ (Temurin/OpenJDK) or set FACTORY_JAVA to your java executable.',
      error_code: 'planner_java_unavailable',
    },
    {
      id: 'tla2tools',
      label: 'TLA+ TLC model checker (tla2tools.jar)',
      ok: true,
      status: 'ok',
      required: true,
      path: '<repo>/tools/tla2tools.jar',
      source: 'repo_relative',
      summary: 'Found tla2tools.jar.',
      remediation: null,
      error_code: null,
    },
    {
      id: 'ontology',
      label: 'System Ontology workspace',
      ok: true,
      status: 'ok',
      required: true,
      path: '<repo>/system-ontology',
      source: 'repo_relative',
      summary: 'Found system-ontology.',
      remediation: null,
      error_code: null,
    },
    {
      id: 'model_endpoint',
      label: 'Model endpoint (OpenAI-compatible / Codex bridge)',
      ok: false,
      status: 'unreachable',
      required: true,
      path: null,
      source: 'env:FACTORY_MODEL_URL',
      summary: 'Could not reach model endpoint at http://127.0.0.1:4141.',
      remediation: 'Start the Codex bridge or set FACTORY_MODEL_URL / OPENAI_BASE_URL to a reachable endpoint.',
      error_code: 'model_endpoint_unavailable',
    },
  ],
  remediations: [
    {
      id: 'java',
      code: 'planner_java_unavailable',
      title: 'Java runtime (JDK 11+)',
      status: 'missing',
      message: 'Java 11+ was not found on PATH, JAVA_HOME, or standard JDK directories.',
      action: 'Install Java 17+ (Temurin/OpenJDK) or set FACTORY_JAVA to your java executable.',
    },
    {
      id: 'model_endpoint',
      code: 'model_endpoint_unavailable',
      title: 'Model endpoint (OpenAI-compatible / Codex bridge)',
      status: 'unreachable',
      message: 'Could not reach model endpoint at http://127.0.0.1:4141.',
      action: 'Start the Codex bridge or set FACTORY_MODEL_URL / OPENAI_BASE_URL to a reachable endpoint.',
    },
  ],
};

function createTestHost() {
  const container = dom.window.document.createElement('div');
  dom.window.document.body.appendChild(container);
  const root = createRoot(container);
  return {
    container,
    root,
    async unmount() {
      await act(async () => {
        root.unmount();
      });
      container.remove();
    },
  };
}

test('CdrWaveIntakeCard: default Auto never submits {C:4,D:2,R:4}, Single Wave calls /api/factory/intent/runs, target switch preserves prompt, dynamic quant/KV & zero /home/tcpuser01, #473 preflight banner', async () => {
  const calls = [];
  let singleWaveShouldFail = false;

  globalThis.fetch = async (input, init = {}) => {
    const url = String(input);
    const method = (init.method || 'GET').toUpperCase();
    const body = typeof init.body === 'string' ? JSON.parse(init.body) : null;
    calls.push({ url, method, body });

    if (url.includes('/api/factory/cockpit/models')) {
      return jsonResponse(dynamicCatalogFixture);
    }
    if (url.includes('/api/factory/cockpit/preflight')) {
      return jsonResponse(brokenPreflightFixture);
    }
    if (url.includes('/api/factory/cockpit/continuous-runs') && method === 'POST') {
      return jsonResponse({
        campaign_id: 'crun-test-auto-01',
        status: 'running',
        prompt: body.prompt,
        target_profile: body.target_profile,
        dimension_shape: body.dimension_shape,
        deliveries_per_run: body.deliveries_per_run || 32,
        iterations_k: body.iterations_k || 8,
        current_iteration: 1,
        carryover_enabled: true,
        stop_after_current: false,
        created_at: 1734430000,
        updated_at: 1734430000,
        iterations: [
          {
            iteration: 1,
            status: 'running',
            parent_winner: null,
          },
        ],
      });
    }
    if (url.includes('/api/factory/intent/runs') && method === 'POST') {
      if (singleWaveShouldFail) {
        return jsonResponse({ detail: 'TLA+ TLC jar missing; set FACTORY_TLA2TOOLS to a valid tla2tools.jar.' }, 422);
      }
      return jsonResponse({ intent_id: 'intent-live-001', run_id: 'intent-live-001' });
    }
    if (url.includes('/api/factory/intents')) {
      throw new Error('Dead legacy /api/factory/intents endpoint must NEVER be called!');
    }
    return jsonResponse({ detail: `Unexpected route: ${method} ${url}` }, 404);
  };

  const host = createTestHost();
  try {
    await act(async () => {
      host.root.render(
        React.createElement(CdrWaveIntakeCard, {
          defaultProfile: 'bluezone-sm89',
          initialContinuousMode: true,
        }),
      );
    });
    await flushMicrotasks();

    // 1. #473 Actionable Preflight Banner renders missing Java & Model Endpoint remediations (never Unclassified)
    const banner = host.container.querySelector('[data-testid="cockpit-preflight-banner"]');
    assert.ok(banner, 'Expected #473 preflight banner when prerequisites are missing');
    assert.match(banner.textContent || '', /FACTORY_JAVA/i);
    assert.match(banner.textContent || '', /FACTORY_MODEL_URL|Codex bridge/i);
    assert.doesNotMatch(banner.textContent || '', /Unclassified wave error/i);
    assert.ok(host.container.querySelector('[data-testid="preflight-remediation-java"]'));
    assert.ok(host.container.querySelector('[data-testid="preflight-remediation-model_endpoint"]'));

    // 2. Default Auto mode: shape input initializes to 'auto' (NOT '4x2x4' or '8x2x4')
    const shapeInput = host.container.querySelector('[data-testid="wave-shape-input"]');
    assert.ok(shapeInput, 'Expected wave-shape-input');
    assert.equal(shapeInput.value, 'auto');

    // Submit Continuous Run in default Auto mode — counterexample check: MUST NOT send {C:4,D:2,R:4} or '4x2x4'
    const contSubmit = host.container.querySelector('[data-testid="factory-runs-continuous-run-submit"]');
    assert.ok(contSubmit);
    await act(async () => {
      contSubmit.click();
    });
    await flushMicrotasks();

    const contPost = calls.find((c) => c.method === 'POST' && c.url.includes('/api/factory/cockpit/continuous-runs'));
    assert.ok(contPost, 'Expected POST /api/factory/cockpit/continuous-runs');
    assert.equal(contPost.body.dimension_shape, 'auto');
    assert.notEqual(contPost.body.dimension_shape, '4x2x4');
    assert.notEqual(contPost.body.dimension_shape, '8x2x4');
    assert.doesNotMatch(JSON.stringify(contPost.body), /"C"\s*:\s*4.*"D"\s*:\s*2.*"R"\s*:\s*4/);

    // 3. Dynamic Quant & KV options populated from API (NOT closed 4-quant / 3-KV lists!)
    const quantSelect = host.container.querySelector('[data-testid="cdr-weight-quant-select"]');
    const kvSelect = host.container.querySelector('[data-testid="cdr-kv-cache-select"]');
    assert.ok(quantSelect && kvSelect);
    const quantValues = Array.from(quantSelect.querySelectorAll('option')).map((o) => o.value);
    const kvValues = Array.from(kvSelect.querySelectorAll('option')).map((o) => o.value);
    for (const q of ['auto', 'Q4_K_M', 'Q5_K_M', 'Q6_K', 'Q8_0', 'IQ3_M', 'BF16']) {
      assert.ok(quantValues.includes(q), `Missing dynamic quant option ${q}: ${quantValues.join(', ')}`);
    }
    for (const kv of ['auto', 'f16', 'bf16', 'q8_0', 'q5_1', 'q4_0', 'iq4_nl']) {
      assert.ok(kvValues.includes(kv), `Missing dynamic KV option ${kv}: ${kvValues.join(', ')}`);
    }

    // 4. Local GGUF Registration placeholder has ZERO /home/tcpuser01 hardcode
    const regToggle = host.container.querySelector('[data-testid="cdr-register-model-toggle"]');
    assert.ok(regToggle);
    await act(async () => {
      regToggle.click();
    });
    await flushMicrotasks();
    const localPathInput = host.container.querySelector('[data-testid="cdr-register-local-path-input"]');
    assert.ok(localPathInput);
    assert.doesNotMatch(localPathInput.getAttribute('placeholder') || '', /tcpuser01|LFM2\.5/i);

    // 5. Target switch preserves user-edited prompt (explicit preset button still replaces)
    const promptArea = host.container.querySelector('[data-testid="factory-runs-wave-intake-prompt"]');
    const profileSelect = host.container.querySelector('[data-testid="wave-intake-profile"]');
    assert.ok(promptArea && profileSelect);
    const customPrompt = 'Optimize Qwen3-14B Q5_K_M decode latency with bf16 KV cache on my custom benchmark';
    await act(async () => {
      setControlValue(promptArea, customPrompt);
    });
    await act(async () => {
      setControlValue(profileSelect, 'spark-gb10');
    });
    await flushMicrotasks();
    assert.equal(promptArea.value, customPrompt, 'Switching target profile MUST preserve user-edited prompt');

    // Explicit preset button still applies its preset when clicked
    const sparkPresetBtn = host.container.querySelector('[data-testid="factory-runs-wave-intake-preset-spark-gb10"]');
    assert.ok(sparkPresetBtn);
    await act(async () => {
      sparkPresetBtn.click();
    });
    await flushMicrotasks();
    assert.match(promptArea.value, /spark-gb10/i);
    assert.equal(shapeInput.value, 'auto', 'Preset must also keep dimension_shape auto');

    // 6. Single Wave calls real /api/factory/intent/runs (NOT dead /api/factory/intents!)
    const singleBtn = host.container.querySelector('[data-testid="intake-mode-single"]');
    assert.ok(singleBtn);
    await act(async () => {
      singleBtn.click();
    });
    await flushMicrotasks();

    const singleSubmit = host.container.querySelector('[data-testid="factory-runs-wave-intake-submit"]');
    assert.ok(singleSubmit);
    await act(async () => {
      singleSubmit.click();
    });
    await flushMicrotasks();

    const intentPost = calls.find((c) => c.method === 'POST' && c.url.includes('/api/factory/intent/runs'));
    assert.ok(intentPost, 'Expected Single Wave to POST /api/factory/intent/runs');
    assert.equal(intentPost.body.target, 'spark-gb10');
    assert.equal(intentPost.body.dimension_shape, 'auto');
    assert.ok(typeof intentPost.body.text === 'string' && intentPost.body.text.length > 10);
    assert.equal(
      calls.filter((c) => c.url.includes('/api/factory/intents')).length,
      0,
      'Dead /api/factory/intents must NEVER be invoked',
    );

    // Counterexample: explicit custom shape '6x3x4' IS parsed & forwarded as {C:6,D:3,R:4} when user enters it
    await act(async () => {
      setControlValue(shapeInput, '6x3x4');
    });
    await act(async () => {
      singleSubmit.click();
    });
    await flushMicrotasks();
    const customIntentPosts = calls.filter((c) => c.method === 'POST' && c.url.includes('/api/factory/intent/runs'));
    assert.deepEqual(customIntentPosts.at(-1).body.dimension_shape, { C: 6, D: 3, R: 4 });

    // Real error detail surfaced on failure
    singleWaveShouldFail = true;
    await act(async () => {
      singleSubmit.click();
    });
    await flushMicrotasks();
    const feedback = host.container.querySelector('[data-testid="factory-runs-wave-intake-feedback"]');
    assert.match(feedback?.textContent || '', /FACTORY_TLA2TOOLS/);
  } finally {
    await host.unmount();
  }
});

test('CdrMatrixInspectorPanel paginates past 24 and 64 rows across all 4096 rows and displays total_candidates + display_title', async () => {
  const TOTAL_ROWS = 4096;
  const matrixFetches = [];

  globalThis.fetch = async (input) => {
    const url = new URL(String(input), 'http://localhost:5175');
    if (url.pathname === '/api/factory/cockpit/waves/wave-4096-ui/cdr') {
      return jsonResponse({
        wave_id: 'wave-4096-ui',
        display_title: 'LFM2.5-24B on bluezone-sm89 - Full 4096 sweep',
        source: 'cdr_report',
        target_profile: 'bluezone-sm89',
        dimension_shape: '16x16x16',
        deliveries_budget: TOTAL_ROWS,
        total_matrix: TOTAL_ROWS,
        slots: [
          { dimension: 'compute', slot_id: 'C_compute', option_count: 16, options: ['c-0', 'c-1'] },
          { dimension: 'data', slot_id: 'D_data', option_count: 16, options: ['d-0', 'd-1'] },
          { dimension: 'runtime', slot_id: 'R_runtime', option_count: 16, options: ['r-0', 'r-1'] },
        ],
        funnel: {
          patch_count: 48,
          raw_total: TOTAL_ROWS,
          rejected_traits: 0,
          after_traits: TOTAL_ROWS,
          rejected_ledger: 0,
          rejected_memory: 0,
          after_ledger: TOTAL_ROWS,
          rejected_scorer: 0,
          selected_total: TOTAL_ROWS,
          unique_source_builds: 48,
          build_dedup_ratio: 85.3,
          rejection_samples: [],
        },
        effectiveness: {
          predicted_top1_combo_id: 'combo-0000',
          winner_combo_id: 'combo-0000',
          winner_actual_tok_s: 495.0,
          measured_count: TOTAL_ROWS,
          delivered_combos: TOTAL_ROWS,
          top_3_hit: true,
          spearman_rho: 0.99,
          mae_tok_s: 5.0,
        },
        matrix: Array.from({ length: 64 }, (_, i) => ({
          combo_id: `combo-${String(i).padStart(4, '0')}`,
          choices: { compute: `c-${i % 16}`, data: `d-${i % 16}`, runtime: `r-${i % 16}` },
          predicted_tok_s: 500 - i * 0.05,
          actual_tok_s: 495 - i * 0.05,
          parity: true,
          status: 'measured',
        })),
        rejected_samples: [],
      });
    }
    if (url.pathname === '/api/factory/cockpit/waves/wave-4096-ui/matrix') {
      const offset = Number(url.searchParams.get('offset') || '0');
      const limit = Number(url.searchParams.get('limit') || '25');
      matrixFetches.push({ offset, limit });
      const end = Math.min(TOTAL_ROWS, offset + limit);
      const rows = [];
      for (let i = offset; i < end; i += 1) {
        rows.push({
          combo_id: `combo-${String(i).padStart(4, '0')}`,
          choices: { compute: `c-${i % 16}`, data: `d-${(i >> 4) % 16}`, runtime: `r-${(i >> 8) % 16}` },
          predicted_tok_s: Number((500 - i * 0.05).toFixed(2)),
          actual_tok_s: Number((495 - i * 0.05).toFixed(2)),
          parity: true,
          status: 'measured',
        });
      }
      return jsonResponse({
        wave_id: 'wave-4096-ui',
        display_title: 'LFM2.5-24B on bluezone-sm89 - Full 4096 sweep',
        historical: false,
        source: 'cdr_report',
        offset,
        limit,
        total: TOTAL_ROWS,
        has_more: end < TOTAL_ROWS,
        next_offset: end < TOTAL_ROWS ? end : null,
        matrix: rows,
      });
    }
    return jsonResponse({ detail: `Unexpected route ${url.pathname}` }, 404);
  };

  const host = createTestHost();
  try {
    await act(async () => {
      host.root.render(
        React.createElement(CdrMatrixInspectorPanel, {
          activeProfile: HARDWARE_MODEL_PROFILES['bluezone-sm89'],
          waves: [
            {
              wave_id: 'wave-4096-ui',
              display_title: 'LFM2.5-24B on bluezone-sm89 - Full 4096 sweep',
              historical: false,
              target_profile: 'bluezone-sm89',
              model: 'LFM2.5-24B',
              status: 'completed',
              total_candidates: TOTAL_ROWS,
              candidates_truncated: true,
              candidates: [],
            },
          ],
        }),
      );
    });
    await flushMicrotasks();

    // Verify display_title & total_candidates rendered
    assert.match(host.container.textContent || '', /LFM2\.5-24B on bluezone-sm89 - Full 4096 sweep/);
    assert.match(host.container.textContent || '', /4096/);

    // Page 1 at default pageSize=25 shows 25 rows (already past old silent .slice(0, 24)!)
    const initialRows = host.container.querySelectorAll('[data-testid="cdr-predicted-vs-actual-table"] tbody tr');
    assert.equal(initialRows.length, 25, 'Expected 25 rows on page 1 (no silent 24-row truncation)');
    const summaryText = host.container.querySelector('[data-testid="cdr-matrix-pagination-summary"]');
    assert.match(summaryText?.textContent || '', /1.*25.*4096/);
    const indicator1 = host.container.querySelector('[data-testid="cdr-matrix-page-indicator"]');
    assert.match(indicator1?.textContent || '', /Page\s+1\s*\/\s*164/);

    // Switch page size to 100 -> renders 100 rows (past BOTH 24 and 64!)
    const pageSizeSelect = host.container.querySelector('[data-testid="cdr-matrix-page-size"]');
    assert.ok(pageSizeSelect);
    await act(async () => {
      setControlValue(pageSizeSelect, '100');
    });
    await flushMicrotasks();

    const rows100 = host.container.querySelectorAll('[data-testid="cdr-predicted-vs-actual-table"] tbody tr');
    assert.equal(rows100.length, 100, 'Expected 100 rows when page size is 100 (past 64 cap!)');
    assert.match(rows100[99].textContent || '', /combo-0099/);

    // Click Next -> fetches offset=100&limit=100 and renders combo-0100..combo-0199
    const nextBtn = host.container.querySelector('[data-testid="cdr-matrix-next-page"]');
    assert.ok(nextBtn && !nextBtn.disabled);
    await act(async () => {
      nextBtn.click();
    });
    await flushMicrotasks();

    const rowsPage2 = host.container.querySelectorAll('[data-testid="cdr-predicted-vs-actual-table"] tbody tr');
    assert.equal(rowsPage2.length, 100);
    assert.match(rowsPage2[0].textContent || '', /combo-0100/);
    assert.match(rowsPage2[99].textContent || '', /combo-0199/);
    assert.ok(matrixFetches.some((f) => f.offset === 100 && f.limit === 100));
  } finally {
    await host.unmount();
  }
});

test('OptimizeMyModelView wires #473 preflight banner, surfaces clarification_required cleanly, preserves #481/#482 theme, and sends dimension_shape=auto', async () => {
  const postBodies = [];
  globalThis.fetch = async (input, init = {}) => {
    const url = String(input);
    const method = (init.method || 'GET').toUpperCase();
    if (url.includes('/api/factory/cockpit/snapshot')) {
      return jsonResponse({
        schema_version: 'factory.cockpit.snapshot/1',
        generated_at: 1734430000,
        generated_at_iso: '2026-12-17T12:00:00Z',
        loops: {
          factory: { status: 'live', label: 'Factory' },
          lab: { status: 'offline', label: 'Lab' },
          rsi: { status: 'offline', label: 'RSI' },
        },
        intent_runs: [],
        planner_runs: [],
        scheduler_runs: [],
        lab_requests: [],
        rsi_status: null,
        cdr_waves: { waves: [], progression: [], active_profile: { target_profile: 'bluezone-sm89', model: 'IBM Granite-4.0-H-Tiny' } },
        continuous_runs: { active_campaign: null, campaigns: [] },
        slots: [],
      });
    }
    if (url.includes('/api/factory/cockpit/models')) {
      return jsonResponse(dynamicCatalogFixture);
    }
    if (url.includes('/api/factory/cockpit/preflight')) {
      return jsonResponse(brokenPreflightFixture);
    }
    if (url.includes('/api/factory/cockpit/continuous-runs') && method === 'POST') {
      const body = JSON.parse(String(init.body || '{}'));
      postBodies.push(body);
      return jsonResponse(
        {
          detail: {
            code: 'clarification_required',
            message: 'clarification_required: Please confirm whether you want strict lossless accuracy or maximum decode speed.',
          },
        },
        422,
      );
    }
    return jsonResponse({ detail: `Unexpected route ${method} ${url}` }, 404);
  };

  const host = createTestHost();
  try {
    await act(async () => {
      host.root.render(
        React.createElement(OptimizeMyModelView, {
          onOpenDevCockpit: () => undefined,
        }),
      );
    });
    await flushMicrotasks();

    // Preserves #481/#482 .sf-cockpit theme root & primary testids
    const viewRoot = host.container.querySelector('[data-testid="optimize-my-model-view"]');
    assert.ok(viewRoot, 'Expected optimize-my-model-view');
    assert.ok(viewRoot.classList.contains('sf-cockpit'), 'Must preserve sf-cockpit theme class from #481/#482');

    // #473 Preflight banner surfaces actionable missing Java + model endpoint instructions
    const preflightBanner = host.container.querySelector('[data-testid="optimize-preflight-banner"]');
    assert.ok(preflightBanner, 'Expected optimize-preflight-banner');
    assert.match(preflightBanner.textContent || '', /FACTORY_JAVA/);
    assert.match(preflightBanner.textContent || '', /FACTORY_MODEL_URL|Codex bridge/i);
    assert.ok(host.container.querySelector('[data-testid="optimize-preflight-java"]'));
    assert.ok(host.container.querySelector('[data-testid="optimize-preflight-model_endpoint"]'));

    // Click Start Optimization -> submits dimension_shape='auto' and handles clarification_required cleanly!
    const startBtn = host.container.querySelector('[data-testid="optimize-start-btn"]');
    assert.ok(startBtn);
    await act(async () => {
      startBtn.click();
    });
    await flushMicrotasks();

    assert.equal(postBodies.length, 1);
    assert.equal(postBodies[0].dimension_shape, 'auto');
    assert.notEqual(postBodies[0].dimension_shape, '4x2x4');

    const followUp = host.container.querySelector('[data-testid="optimize-clarification-followup"]');
    assert.ok(followUp, 'Expected friendly clarification follow-up card instead of raw failure');
    assert.match(followUp.textContent || '', /strict lossless accuracy|maximum decode speed/i);
    assert.equal(
      host.container.querySelector('[data-testid="optimize-error-banner"]'),
      null,
      'clarification_required should present friendly follow-up instead of raw error banner',
    );
  } finally {
    await host.unmount();
  }
});

test('cockpitApi typed helpers fetchWaveCandidates, fetchWaveMatrix, and fetchCockpitPreflight serialize query bounds cleanly', async () => {
  const requested = [];
  globalThis.fetch = async (input) => {
    const url = String(input);
    requested.push(url);
    if (url.includes('/candidates')) {
      return jsonResponse({
        wave_id: 'w-4096',
        display_title: 'Granite on bluezone-sm89 - Sweep',
        historical: false,
        offset: 100,
        limit: 50,
        total: 4096,
        total_candidates: 4096,
        has_more: true,
        next_offset: 150,
        candidates: [{ id: 'cand-0100', decode_tok_s: 450.0 }],
      });
    }
    if (url.includes('/matrix')) {
      return jsonResponse({
        wave_id: 'w-4096',
        display_title: 'Granite on bluezone-sm89 - Sweep',
        historical: false,
        source: 'cdr_report',
        offset: 200,
        limit: 100,
        total: 4096,
        has_more: true,
        next_offset: 300,
        matrix: [{ combo_id: 'combo-0200', choices: { compute: 'c-0' }, status: 'measured' }],
      });
    }
    if (url.includes('/preflight')) {
      return jsonResponse(brokenPreflightFixture);
    }
    return jsonResponse({ detail: 'not found' }, 404);
  };

  const cPage = await fetchWaveCandidates('w-4096', { offset: 100, limit: 50 });
  assert.equal(cPage.total, 4096);
  assert.equal(cPage.next_offset, 150);
  assert.equal(cPage.candidates[0].id, 'cand-0100');

  const mPage = await fetchWaveMatrix('w-4096', { offset: 200, limit: 100 });
  assert.equal(mPage.total, 4096);
  assert.equal(mPage.matrix[0].combo_id, 'combo-0200');

  const pf = await fetchCockpitPreflight();
  assert.equal(pf.schema, 'factory.preflight/1');
  assert.equal(pf.ok, false);
  assert.equal(pf.remediations.length, 2);

  assert.equal(typeof cockpitApi.fetchWaveCandidates, 'function');
  assert.equal(typeof cockpitApi.fetchWaveMatrix, 'function');
  assert.equal(typeof cockpitApi.fetchCockpitPreflight, 'function');
  const viaMethod = await cockpitApi.fetchCockpitPreflight();
  assert.equal(viaMethod.schema, 'factory.preflight/1');
  assert.ok(requested[0].includes('/api/factory/cockpit/waves/w-4096/candidates?offset=100&limit=50'));
  assert.ok(requested[1].includes('/api/factory/cockpit/waves/w-4096/matrix?offset=200&limit=100'));
  assert.ok(requested[2].includes('/api/factory/cockpit/preflight'));
});
