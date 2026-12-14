import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import { build } from 'esbuild';
import i18next from 'i18next';
import { JSDOM } from 'jsdom';
import React, { act } from 'react';
import { initReactI18next } from 'react-i18next';
import {
  canCompileStage0,
  canLockStage0,
  computeMemoryFeasibility,
  extractOptionAnchors,
  isStage0InputsDirty,
  nextPollDelayMs,
  remainingBlockingCount,
  sortStage0Questions,
  stage0InputsSignature,
} from '../src/features/factoryRuns/stage0Model.ts';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const FACTORY_DIR = path.join(ROOT, 'src', 'features', 'factoryRuns');
const panelSrc = readFileSync(path.join(FACTORY_DIR, 'Stage0IntakePanel.tsx'), 'utf8');
const drawerSrc = readFileSync(path.join(FACTORY_DIR, 'Stage0DrawerContent.tsx'), 'utf8');
const apiSrc = readFileSync(path.join(FACTORY_DIR, 'stage0Api.ts'), 'utf8');
const modelSrc = readFileSync(path.join(FACTORY_DIR, 'stage0Model.ts'), 'utf8');
const pageSrc = readFileSync(path.join(FACTORY_DIR, 'SoftwareFactoryPage.tsx'), 'utf8');
const en = JSON.parse(readFileSync(path.join(ROOT, 'src', 'i18n', 'locales', 'en.json'), 'utf8'));
const zh = JSON.parse(readFileSync(path.join(ROOT, 'src', 'i18n', 'locales', 'zh.json'), 'utf8'));

function flattenKeys(obj, prefix = '', out = new Set()) {
  for (const [k, v] of Object.entries(obj)) {
    const full = prefix ? `${prefix}.${k}` : k;
    out.add(full);
    if (v && typeof v === 'object' && !Array.isArray(v)) flattenKeys(v, full, out);
  }
  return out;
}

function collectStrings(obj, out = []) {
  for (const v of Object.values(obj)) {
    if (typeof v === 'string') out.push(v);
    else if (v && typeof v === 'object') collectStrings(v, out);
  }
  return out;
}

test('computeMemoryFeasibility handles MiMo overflow (155.87 / 118.51 GiB), fit, tight fit, and null/zero guards', () => {
  const mimo = computeMemoryFeasibility({
    default_pool: 'mem0',
    model_weight_gib: 155.87,
    allocatable_gib: 118.51,
    misfits: [
      {
        pool: 'mem0',
        model_weight_gib: 155.87,
        pool_capacity_gib: 118.51,
        capacity_is_allocatable: true,
        deficit_gib: 37.36,
      },
    ],
    probed_facts: [],
  });
  assert.equal(mimo.weightGib, 155.87);
  assert.equal(mimo.capacityGib, 118.51);
  assert.equal(mimo.deficitGib, 37.36);
  assert.equal(mimo.spills, true);
  assert.equal(mimo.fillPercent, 100);
  assert.equal(mimo.capacityMarkerPercent, 76);
  assert.equal(mimo.capacityIsAllocatable, true);
  assert.equal(mimo.tone, 'bad');

  const fits = computeMemoryFeasibility({
    default_pool: 'mem0',
    model_weight_gib: 50,
    allocatable_gib: 100,
    misfits: [],
    probed_facts: [],
  });
  assert.equal(fits.spills, false);
  assert.equal(fits.deficitGib, 0);
  assert.equal(fits.fillPercent, 50);
  assert.equal(fits.capacityMarkerPercent, 100);
  assert.equal(fits.tone, 'good');

  const tight = computeMemoryFeasibility({
    default_pool: 'vram',
    model_weight_gib: 90,
    pool_capacity_bytes: 100 * 1024 ** 3,
    misfits: [],
    probed_facts: [],
  });
  assert.equal(tight.spills, false);
  assert.equal(tight.fillPercent, 90);
  assert.equal(tight.capacityIsAllocatable, false);
  assert.equal(tight.tone, 'warn');

  const missing = computeMemoryFeasibility(null);
  assert.equal(missing.weightGib, null);
  assert.equal(missing.capacityGib, null);
  assert.equal(missing.fillPercent, 0);
  assert.equal(missing.spills, false);

  const zeroCap = computeMemoryFeasibility({
    default_pool: 'mem0',
    model_weight_gib: 12,
    allocatable_gib: 0,
    misfits: [],
  });
  assert.equal(zeroCap.capacityGib, null);
  assert.equal(zeroCap.fillPercent, 0);
});

test('sortStage0Questions orders blocking first and impact high > medium > low (numeric or string)', () => {
  const input = [
    { id: 'opt-hi', kind: 'k', impact: 'high', blocking: false, prompt: 'a', options: [] },
    { id: 'blk-lo', kind: 'k', impact: 'low', blocking: true, prompt: 'b', options: [] },
    { id: 'blk-hi', kind: 'k', impact: 95, blocking: true, prompt: 'c', options: [] },
    { id: 'blk-med', kind: 'k', impact: 'medium', blocking: true, prompt: 'd', options: [] },
    { id: 'opt-lo', kind: 'k', impact: 'low', blocking: false, prompt: 'e', options: [] },
  ];
  const sorted = sortStage0Questions(input);
  assert.deepEqual(
    sorted.map((q) => q.id),
    ['blk-hi', 'blk-med', 'blk-lo', 'opt-hi', 'opt-lo'],
  );
  assert.equal(input[0].id, 'opt-hi');
});

test('extractOptionAnchors exposes exact contract parameters for advisor and scalar questions', () => {
  const advisorMap = new Map([
    [
      'characterize-baseline',
      {
        id: 'characterize-baseline',
        title: 'Characterize unchanged baseline first',
        summary: 'Measure baseline metrics.',
        recommended: false,
        mode: 'characterize',
        freedom: 'no_source_edits',
        safety_bar: 'L2_greedy_exact',
        memory_tradeoff: 'Bounds to 108 GiB.',
        speed_expectation: 'Reference arm.',
        pros: ['Clean baseline'],
        cons: ['No speedup'],
        fact_refs: ['F1'],
        patch: {
          mode: 'characterize',
          freedom: 'no_source_edits',
          safety_bar: 'L2_greedy_exact',
          memory_limit: '108 GiB',
          streaming: true,
        },
      },
    ],
  ]);
  assert.deepEqual(
    extractOptionAnchors({ id: 'characterize-baseline', label: 'Baseline' }, advisorMap, 'advisor_strategy'),
    [
      { key: 'mode', value: 'characterize' },
      { key: 'freedom', value: 'no_source_edits' },
      { key: 'safety_bar', value: 'L2_greedy_exact' },
      { key: 'memory_limit', value: '108 GiB' },
      { key: 'streaming', value: 'true' },
    ],
  );
  assert.deepEqual(extractOptionAnchors({ id: '8192', label: '8192 tokens' }, undefined, 'context_length'), [
    { key: 'context_length', value: '8192 tokens' },
  ]);
  assert.deepEqual(extractOptionAnchors({ id: 'use_harness', label: 'Use harness' }, undefined, 'harness_conflict'), [
    { key: 'harness', value: 'use_harness' },
  ]);
});

test('canLockStage0, remainingBlockingCount, and canCompileStage0 match backend two-phase commit gates', () => {
  const basePlan = { state: 'READY_TO_LOCK', total_blocking_questions: 0, questions: [] };
  assert.equal(canLockStage0({ locked: false, stage0_plan: basePlan }), true);
  assert.equal(canLockStage0({ locked: true, stage0_plan: basePlan }), false);
  assert.equal(
    canLockStage0({ locked: false, stage0_plan: { ...basePlan, state: 'AWAIT_CONFIRMATION' } }),
    false,
  );
  assert.equal(
    canLockStage0({ locked: false, stage0_plan: { ...basePlan, total_blocking_questions: 2 } }),
    false,
  );
  assert.equal(
    remainingBlockingCount({
      locked: false,
      stage0_plan: { ...basePlan, total_blocking_questions: 1, questions: [{ blocking: true }, { blocking: true }] },
    }),
    2,
  );
  assert.equal(canCompileStage0({ locked: false, overlay_check: { ok: true } }), false);
  assert.equal(canCompileStage0({ locked: true, overlay_check: { ok: false } }), false);
  assert.equal(canCompileStage0({ locked: true, overlay_check: null }), false);
  assert.equal(canCompileStage0({ locked: true, overlay_check: { ok: true } }), true);
});

test('nextPollDelayMs backs off exponentially and caps at maxMs', () => {
  assert.equal(nextPollDelayMs(0), 1200);
  assert.equal(nextPollDelayMs(1), 2400);
  assert.equal(nextPollDelayMs(2), 4800);
  assert.equal(nextPollDelayMs(3), 9600);
  assert.equal(nextPollDelayMs(4), 15000);
  assert.equal(nextPollDelayMs(12), 15000);
  assert.equal(nextPollDelayMs(2, 500, 1500), 1500);
});

test('Stage0IntakePanel and SoftwareFactoryPage enforce testids, lock gates, doc isolation, zero CJK, and polling retry', () => {
  for (const tid of [
    'sf-stage0-target-select',
    'sf-stage0-harness-select',
    'sf-stage0-prompt',
    'sf-stage0-plan-btn',
    'sf-stage0-state',
    'sf-stage0-memory-bar',
    'sf-stage0-policy-notice',
    'sf-stage0-conflicts',
    'sf-stage0-question-',
    'sf-stage0-option-',
    'sf-stage0-ontology-drawer',
    'sf-stage0-dirty-notice',
    'sf-stage0-lock-btn',
    'sf-stage0-compile-btn',
  ]) {
    assert.ok(panelSrc.includes(tid), `missing data-testid ${tid}`);
  }
  for (const tid of [
    'sf-intent-mode-guided',
    'sf-intent-stage0-summary',
    'sf-intent-poll-retry',
    'sf-intent-targets-list',
  ]) {
    assert.ok(pageSrc.includes(tid), `missing SoftwareFactoryPage marker ${tid}`);
  }

  assert.match(panelSrc, /canLockStage0\(session\)/);
  assert.match(panelSrc, /canCompileStage0\(session\)/);
  assert.match(panelSrc, /disabled=\{!lockAllowed \|\| busyAction\}/);
  assert.match(panelSrc, /disabled=\{!compileAllowed \|\| !envReady \|\| compilerBusy \|\| busyAction\}/);
  assert.match(panelSrc, /useEffect\(\(\) => \(\) => \{\s*reqSeqRef\.current \+= 1;\s*\}, \[\]\)/);
  assert.match(panelSrc, /await readPlanDocs\(docFiles\)[\s\S]{0,60}if \(!isCurrent\(\)\) return;/);
  assert.match(panelSrc, /uploadFile\(\{ file, role: 'reference' \}\)[\s\S]{0,80}if \(!isCurrent\(\)\) return;/);
  assert.match(drawerSrc, /advisor\.speed_expectation/);
  assert.doesNotMatch(apiSrc, /\bgetSession\s*:/);
  assert.match(panelSrc, /accept="\.md,\.txt,\.pdf"/);
  assert.doesNotMatch(panelSrc, /accept="[^"]*\.(yaml|yml|toml)/i);

  for (const [name, src] of [
    ['Stage0IntakePanel.tsx', panelSrc],
    ['Stage0DrawerContent.tsx', drawerSrc],
    ['stage0Api.ts', apiSrc],
    ['stage0Model.ts', modelSrc],
    ['SoftwareFactoryPage.tsx', pageSrc],
    ['en.json softwareFactory', JSON.stringify(en.softwareFactory)],
  ]) {
    assert.doesNotMatch(src, /[\u4e00-\u9fff]/, `unexpected CJK character in ${name}`);
  }

  assert.match(pageSrc, /catch \(err\)[\s\S]{0,450}nextPollDelayMs\(consecutiveErrors\)[\s\S]{0,250}window\.setTimeout\(poll,\s*delay\)/);
  assert.deepEqual(
    [...flattenKeys(zh.softwareFactory.stage0, 'softwareFactory.stage0')].sort(),
    [...flattenKeys(en.softwareFactory.stage0, 'softwareFactory.stage0')].sort(),
  );
});

test('en.json softwareFactory.stage0 and new Stage-0 UI sources forbid unanchored ambiguous adjectives', () => {
  const banned = [
    'moderate gain',
    'higher upside',
    'safe headroom',
    'light compression',
    'long doc',
    'general default',
    'leave headroom',
    'best effort',
  ];
  const haystack = [
    ...collectStrings(en.softwareFactory.stage0),
    panelSrc,
    drawerSrc,
    modelSrc,
  ].join('\n');
  for (const phrase of banned) {
    assert.doesNotMatch(
      haystack,
      new RegExp(phrase.replace(/\s+/g, '[\\s-]+'), 'i'),
      `forbidden unanchored adjective "${phrase}" found in Stage-0 UI copy`,
    );
  }
});

test('stage0InputsSignature and isStage0InputsDirty track trimmed plan-bound Step-1 fields without codeDir', () => {
  const baseInputs = {
    targetId: 'mimo-v26-flash-mxfp4-dgx-spark',
    harnessName: 'ifbench-mimo.toml',
    prompt: 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark',
    docFiles: [{ name: 'notes.md', size: 128, lastModified: 1700000000000 }],
    slug: 'mimo-spark',
    revision: '9048bad8',
    repo: 'https://github.com/ggml-org/llama.cpp',
  };
  const readySession = {
    locked: false,
    stage0_plan: { state: 'READY_TO_LOCK', total_blocking_questions: 0, questions: [] },
  };
  const analyzedKey = stage0InputsSignature(baseInputs);

  assert.equal(isStage0InputsDirty(null, analyzedKey, analyzedKey), false);
  assert.equal(isStage0InputsDirty(readySession, null, analyzedKey), false);
  assert.equal(isStage0InputsDirty(readySession, analyzedKey, analyzedKey), false);
  assert.equal(canLockStage0(readySession) && !isStage0InputsDirty(readySession, analyzedKey, analyzedKey), true);

  // Leading/trailing whitespace on trimmed fields matches the trimmed createPlan payload.
  const whitespaceOnly = stage0InputsSignature({
    ...baseInputs,
    prompt: `  ${baseInputs.prompt}\n `,
    slug: ` ${baseInputs.slug} `,
    revision: ` ${baseInputs.revision}\t`,
    repo: ` ${baseInputs.repo} `,
  });
  assert.equal(whitespaceOnly, analyzedKey);
  assert.equal(isStage0InputsDirty(readySession, analyzedKey, whitespaceOnly), false);

  const mutations = [
    ['prompt', { ...baseInputs, prompt: `${baseInputs.prompt} with 16k context` }],
    ['targetId', { ...baseInputs, targetId: '' }],
    ['harnessName', { ...baseInputs, harnessName: '' }],
    ['docFiles added', { ...baseInputs, docFiles: [...baseInputs.docFiles, { name: 'extra.txt', size: 10, lastModified: 2 }] }],
    ['docFiles removed', { ...baseInputs, docFiles: [] }],
    ['docFiles name', { ...baseInputs, docFiles: [{ name: 'other.md', size: 128, lastModified: 1700000000000 }] }],
    ['docFiles size', { ...baseInputs, docFiles: [{ name: 'notes.md', size: 256, lastModified: 1700000000000 }] }],
    ['docFiles lastModified', { ...baseInputs, docFiles: [{ name: 'notes.md', size: 128, lastModified: 1700000009999 }] }],
    ['slug', { ...baseInputs, slug: 'mimo-spark-v2' }],
    ['revision', { ...baseInputs, revision: 'deadbeef' }],
    ['repo', { ...baseInputs, repo: 'https://github.com/example/other' }],
  ];

  for (const [label, mutated] of mutations) {
    const mutatedKey = stage0InputsSignature(mutated);
    assert.notEqual(mutatedKey, analyzedKey, `expected signature change for ${label}`);
    const dirty = isStage0InputsDirty(readySession, analyzedKey, mutatedKey);
    assert.equal(dirty, true, `expected inputsDirty=true after editing ${label}`);
    assert.equal(canLockStage0(readySession) && !dirty, false, `expected lockAllowed=false after editing ${label}`);
  }

  // Restoring exact analyzed inputs clears inputsDirty and re-enables lock.
  const restoredKey = stage0InputsSignature({
    ...baseInputs,
    docFiles: [{ name: 'notes.md', size: 128, lastModified: 1700000000000 }],
  });
  assert.equal(restoredKey, analyzedKey);
  assert.equal(isStage0InputsDirty(readySession, analyzedKey, restoredKey), false);
  assert.equal(canLockStage0(readySession) && !isStage0InputsDirty(readySession, analyzedKey, restoredKey), true);

  // Re-analyzing with the mutated inputs clears inputsDirty.
  const reanalyzedKey = stage0InputsSignature({ ...baseInputs, prompt: 'Updated prompt' });
  assert.equal(isStage0InputsDirty(readySession, reanalyzedKey, reanalyzedKey), false);

  // Locked sessions are never marked dirty.
  const lockedSession = { ...readySession, locked: true };
  assert.equal(
    isStage0InputsDirty(lockedSession, analyzedKey, stage0InputsSignature({ ...baseInputs, prompt: 'Other' })),
    false,
  );
});

let cachedStage0Panel = null;
async function loadStage0IntakePanel() {
  if (cachedStage0Panel) return cachedStage0Panel;
  const bundled = await build({
    stdin: {
      contents: `export { Stage0IntakePanel } from './src/features/factoryRuns/Stage0IntakePanel';`,
      resolveDir: ROOT,
      loader: 'tsx',
    },
    bundle: true,
    write: false,
    platform: 'node',
    format: 'esm',
    jsx: 'automatic',
    define: {
      'import.meta.env.VITE_API_BASE': 'undefined',
      'import.meta.env.VITE_WS_BASE': 'undefined',
      'import.meta.env.DEV': 'false',
    },
    plugins: [
      {
        name: 'resolve-bare-packages',
        setup(builder) {
          builder.onResolve({ filter: /^[^./]/ }, (args) => {
            if (args.path.startsWith('node:') || args.path.startsWith('file:')) {
              return { path: args.path, external: true };
            }
            return { path: import.meta.resolve(args.path), external: true };
          });
        },
      },
    ],
  });
  const url = `data:text/javascript;base64,${Buffer.from(bundled.outputFiles[0].contents).toString('base64')}`;
  const mod = await import(url);
  cachedStage0Panel = mod.Stage0IntakePanel;
  return cachedStage0Panel;
}

const SAMPLE_TARGETS = {
  targets: [
    {
      id: 'mimo-v26-flash-mxfp4-dgx-spark',
      title: 'MiMo Spark',
      model: 'mimo',
      model_title: 'MiMo-V2.6-Flash-MOPD',
      model_weight_gib: 50,
      model_weight_dec_gb: 53.7,
      architecture_detail: 'MoE',
      hardware: 'dgx-spark',
      hardware_title: 'DGX Spark',
      environment: 'ubuntu',
      default_pool: 'mem0',
      allocatable_gib: 118.51,
      spills_to_storage: false,
      blocking_gaps: 0,
      conclusion: 'PASS',
      profile: 'dgx-spark',
      planner_compatible: true,
      matching_harnesses: ['ifbench-mimo.toml'],
    },
  ],
  harnesses: [
    {
      config_name: 'ifbench-mimo.toml',
      model_alias: 'mimo',
      context_length: 8192,
      quality_tasks: ['gsm8k'],
      sha256: 'abc123',
    },
  ],
  planner_supported_profiles: ['dgx-spark'],
  external_model_policy: { id: 'P1', topic: 'policy', status: 'open', summary: 'none' },
};

function makeStage0Session({
  id = 'stage0-20261209T120000Z-abc123',
  locked = false,
  state = 'READY_TO_LOCK',
  questions = [],
  answers = { mode: 'improve' },
  overlay_check = null,
} = {}) {
  return {
    id,
    created: 1700000000,
    updated: 1700000001,
    locked,
    compiled_intent_id: null,
    state,
    stage0_plan: {
      schema: 'stage0.plan/1',
      plan_id: id,
      slug: 'mimo-spark',
      raw_text: 'Improve MiMo on Spark',
      state,
      state_history: [state],
      system_facts: {
        target: 'mimo-v26-flash-mxfp4-dgx-spark',
        model: 'mimo',
        model_title: 'MiMo-V2.6-Flash-MOPD',
        model_weight_gib: 50,
        model_weight_dec_gb: 53.7,
        hardware: 'dgx-spark',
        hardware_title: 'DGX Spark',
        environment: 'ubuntu',
        allocatable_gib: 118.51,
        default_pool: 'mem0',
        engine: { name: 'llama.cpp', repository: 'https://github.com/ggml-org/llama.cpp', revision: '9048bad8' },
        misfits: [],
        probed_facts: [],
        planner_seam: { profile: 'dgx-spark', planner_compatible: true },
      },
      intent_choices: { mode: 'improve' },
      fields: {},
      conflicts: [],
      advisor_source: 'deterministic',
      advisor_options: [],
      questions,
      total_blocking_questions: questions.filter((q) => q.blocking).length,
      folded_defaults: [],
      rejected_extractions: [],
      open_policy_questions: [],
      answers,
    },
    target_yaml: locked ? 'id: mimo-spark\n' : null,
    task_input: locked ? { task_id: 'mimo-spark' } : null,
    overlay_check,
    digests: locked
      ? { spec_id: 'mimo-spark', plan_sha256: 'p', target_sha256: 't', task_input_sha256: 'i' }
      : null,
  };
}

function jsonResponse(body, status = 200) {
  return {
    ok: status >= 200 && status < 300,
    status,
    headers: { get: () => 'application/json' },
    json: async () => body,
    text: async () => JSON.stringify(body),
  };
}

async function withStage0Panel(fetchImpl, fn) {
  if (!i18next.isInitialized) {
    await i18next.use(initReactI18next).init({
      lng: 'en',
      resources: { en: { translation: en } },
      interpolation: { escapeValue: false },
    });
  }
  const Stage0IntakePanel = await loadStage0IntakePanel();
  const prevWindow = globalThis.window;
  const prevDocument = globalThis.document;
  const prevFetch = globalThis.fetch;
  const prevAct = globalThis.IS_REACT_ACT_ENVIRONMENT;
  let dom;
  let root;

  try {
    dom = new JSDOM('<!doctype html><html><body><div id="root"></div></body></html>', {
      url: 'http://localhost/',
    });
    globalThis.window = dom.window;
    globalThis.document = dom.window.document;
    globalThis.fetch = fetchImpl;
    globalThis.IS_REACT_ACT_ENVIRONMENT = true;

    // Import react-dom/client after window/document exist so React enables DOM input event delegation.
    const { createRoot } = await import('react-dom/client');
    root = createRoot(document.getElementById('root'));
    const byTid = (tid) => document.querySelector(`[data-testid="${tid}"]`);
    const flush = () =>
      act(async () => {
        await new Promise((r) => setTimeout(r, 0));
      });
    const setValue = async (el, value) => {
      const proto =
        el instanceof dom.window.HTMLTextAreaElement
          ? dom.window.HTMLTextAreaElement.prototype
          : el instanceof dom.window.HTMLSelectElement
            ? dom.window.HTMLSelectElement.prototype
            : dom.window.HTMLInputElement.prototype;
      const setter = Object.getOwnPropertyDescriptor(proto, 'value').set;
      await act(async () => {
        setter.call(el, value);
        el.dispatchEvent(new dom.window.Event('input', { bubbles: true }));
        el.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
      });
    };

    await act(async () => {
      root.render(
        React.createElement(Stage0IntakePanel, {
          targetsData: SAMPLE_TARGETS,
          envReady: true,
          compilerBusy: false,
          onCompiled: () => {},
        }),
      );
    });
    await fn({ dom, byTid, flush, setValue });
  } finally {
    if (root) {
      await act(async () => root?.unmount());
    }
    dom?.window.close();
    globalThis.window = prevWindow;
    globalThis.document = prevDocument;
    globalThis.fetch = prevFetch;
    globalThis.IS_REACT_ACT_ENVIRONMENT = prevAct;
  }
}

test('Stage0IntakePanel disables Step-2 options and Lock when Step-1 inputs turn dirty and recovers on restore or re-analyze', async () => {
  const calls = [];
  let planCount = 0;
  const optionalQuestion = {
    id: 'context_length',
    kind: 'scalar',
    impact: 'low',
    blocking: false,
    prompt: 'Select context length',
    options: [{ id: '8192', label: '8192 tokens' }],
  };

  await withStage0Panel(
    async (url, init) => {
      const endpoint = String(url);
      calls.push({ url: endpoint, body: init?.body ? JSON.parse(init.body) : null });
      if (endpoint.endsWith('/stage0/plan')) {
        planCount += 1;
        return jsonResponse(
          makeStage0Session({
            questions: planCount === 1 ? [optionalQuestion] : [],
          }),
        );
      }
      return jsonResponse(makeStage0Session());
    },
    async ({ byTid, flush, setValue }) => {
      await setValue(byTid('sf-stage0-prompt'), 'Improve MiMo on Spark');
      await act(async () => byTid('sf-stage0-plan-btn').click());
      await flush();

      assert.equal(byTid('sf-stage0-dirty-notice'), null);
      assert.equal(byTid('sf-stage0-lock-btn').disabled, false);
      assert.match(byTid('sf-stage0-lock-btn').textContent, /Lock & Verify Ontology/);
      assert.equal(byTid('sf-stage0-option-context_length-8192').disabled, false);
      const clearAnswerBtn = document.querySelector('.sf-stage0-answers .sf-stage0-chip-remove');
      assert.equal(clearAnswerBtn.disabled, false);

      // Trailing whitespace and compile-only codeDir edits do not mark the plan dirty.
      await setValue(byTid('sf-stage0-prompt'), '  Improve MiMo on Spark  ');
      await setValue(byTid('sf-stage0-code-dir-input'), 'local-workspace');
      assert.equal(byTid('sf-stage0-dirty-notice'), null);
      assert.equal(byTid('sf-stage0-lock-btn').disabled, false);

      // Editing a plan-bound Step-1 input marks the session dirty and disables Step-2 actions + Lock.
      await setValue(byTid('sf-stage0-prompt'), 'Improve MiMo on Spark with 16k context');
      assert.ok(byTid('sf-stage0-dirty-notice'));
      assert.match(byTid('sf-stage0-dirty-notice').textContent, /Step 1 inputs changed/);
      assert.equal(byTid('sf-stage0-lock-btn').disabled, true);
      assert.match(byTid('sf-stage0-lock-btn').textContent, /Re-analyze inputs before locking/);
      assert.equal(byTid('sf-stage0-option-context_length-8192').disabled, true);
      assert.equal(document.querySelector('.sf-stage0-answers .sf-stage0-chip-remove').disabled, true);

      const callsBefore = calls.length;
      await act(async () => {
        byTid('sf-stage0-option-context_length-8192').click();
        byTid('sf-stage0-lock-btn').click();
      });
      await flush();
      assert.equal(calls.length, callsBefore, 'disabled Step-2 option and Lock must trigger zero API calls');

      // Restoring the exact analyzed value clears dirty state and re-enables Lock + options.
      await setValue(byTid('sf-stage0-prompt'), 'Improve MiMo on Spark');
      assert.equal(byTid('sf-stage0-dirty-notice'), null);
      assert.equal(byTid('sf-stage0-lock-btn').disabled, false);
      assert.equal(byTid('sf-stage0-option-context_length-8192').disabled, false);

      // Editing again and re-analyzing clears dirty state and reveals the all-resolved banner.
      await setValue(byTid('sf-stage0-prompt'), 'Improve MiMo on Spark with 32k context');
      assert.ok(byTid('sf-stage0-dirty-notice'));
      await act(async () => byTid('sf-stage0-plan-btn').click());
      await flush();
      assert.equal(byTid('sf-stage0-dirty-notice'), null);
      assert.equal(byTid('sf-stage0-lock-btn').disabled, false);
      assert.ok(document.querySelector('.sf-banner-good'));

      // Editing slug hides the all-resolved banner and blocks Lock again.
      await setValue(byTid('sf-stage0-slug-input'), 'custom-slug');
      assert.ok(byTid('sf-stage0-dirty-notice'));
      assert.equal(document.querySelector('.sf-banner-good'), null);
      assert.equal(byTid('sf-stage0-lock-btn').disabled, true);
    },
  );
});

test('Stage0IntakePanel disables all Step-1 controls while Lock & Verify is in flight and re-enables codeDir after lock', async () => {
  let resolveLock;
  await withStage0Panel(
    async (url) => {
      const endpoint = String(url);
      if (endpoint.endsWith('/stage0/plan')) {
        return jsonResponse(makeStage0Session());
      }
      if (endpoint.endsWith('/confirm')) {
        return new Promise((resolve) => {
          resolveLock = () =>
            resolve(
              jsonResponse(
                makeStage0Session({
                  locked: true,
                  state: 'HANDOFF_TO_STAGE1_COMPILER',
                  overlay_check: {
                    target: 'mimo-spark',
                    ok: true,
                    exit_code: 0,
                    conclusion: 'PASS',
                    blocking_issues: [],
                  },
                }),
              ),
            );
        });
      }
      throw new Error(`unexpected fetch ${endpoint}`);
    },
    async ({ dom, byTid, flush, setValue }) => {
      const docInput = byTid('sf-stage0-docs-input');
      const fakeDoc = {
        name: 'notes.md',
        size: 12,
        lastModified: 1700000000000,
        type: 'text/markdown',
        text: async () => '# stage0 doc',
      };
      Object.defineProperty(docInput, 'files', { configurable: true, value: [fakeDoc] });
      await act(async () => {
        docInput.dispatchEvent(new dom.window.Event('change', { bubbles: true }));
      });
      assert.equal(document.querySelector('.sf-stage0-doc-list .sf-stage0-chip-remove').disabled, false);

      await setValue(byTid('sf-stage0-prompt'), 'Improve MiMo on Spark');
      await act(async () => byTid('sf-stage0-plan-btn').click());
      await flush();

      // Start Lock & Verify and keep the request in flight.
      await act(async () => byTid('sf-stage0-lock-btn').click());
      assert.equal(typeof resolveLock, 'function');

      const step1ControlIds = [
        'sf-stage0-target-select',
        'sf-stage0-harness-select',
        'sf-stage0-prompt',
        'sf-stage0-docs-input',
        'sf-stage0-slug-input',
        'sf-stage0-revision-input',
        'sf-stage0-repo-input',
        'sf-stage0-code-dir-input',
      ];
      for (const tid of step1ControlIds) {
        assert.equal(byTid(tid).disabled, true, `expected ${tid} disabled while Lock & Verify is in flight`);
      }
      assert.equal(
        document.querySelector('.sf-stage0-doc-list .sf-stage0-chip-remove').disabled,
        true,
        'expected doc-remove chip disabled while Lock & Verify is in flight',
      );
      assert.equal(byTid('sf-stage0-lock-btn').disabled, true);
      assert.match(byTid('sf-stage0-lock-btn').textContent, /Locking & Verifying/);

      // Resolve Lock & Verify: plan-bound inputs remain locked, doc remove chip disappears, codeDir re-enables for compile.
      await act(async () => resolveLock());
      await flush();
      for (const tid of step1ControlIds.filter((id) => id !== 'sf-stage0-code-dir-input')) {
        assert.equal(byTid(tid).disabled, true, `expected ${tid} locked after commit`);
      }
      assert.equal(document.querySelector('.sf-stage0-doc-list .sf-stage0-chip-remove'), null);
      assert.equal(byTid('sf-stage0-code-dir-input').disabled, false);
      assert.equal(byTid('sf-stage0-compile-btn').disabled, false);
    },
  );
});

test('Stage0IntakePanel Reset clears session and dirty state cleanly', async () => {
  await withStage0Panel(
    async () => jsonResponse(makeStage0Session()),
    async ({ byTid, flush, setValue }) => {
      await setValue(byTid('sf-stage0-prompt'), 'Improve MiMo on Spark');
      await act(async () => byTid('sf-stage0-plan-btn').click());
      await flush();
      assert.ok(byTid('sf-stage0-state'));

      await setValue(byTid('sf-stage0-prompt'), 'Edited after analyze');
      assert.ok(byTid('sf-stage0-dirty-notice'));

      await act(async () => byTid('sf-stage0-reset-btn').click());
      assert.equal(byTid('sf-stage0-state'), null);
      assert.equal(byTid('sf-stage0-dirty-notice'), null);
      assert.equal(byTid('sf-stage0-lock-btn'), null);
      assert.equal(byTid('sf-stage0-reset-btn'), null);
      assert.equal(byTid('sf-stage0-prompt').disabled, false);
    },
  );
});
