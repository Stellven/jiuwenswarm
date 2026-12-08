import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import {
  canCompileStage0,
  canLockStage0,
  computeMemoryFeasibility,
  extractOptionAnchors,
  nextPollDelayMs,
  remainingBlockingCount,
  sortStage0Questions,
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
  assert.match(panelSrc, /const handleAnswer = \([^)]*\) => \{\s*if \(busyAction\b/);
  assert.match(panelSrc, /className="sf-stage0-chip-remove" disabled=\{busyAction\}[^>]*clearAnswer/);
  assert.match(panelSrc, /disabled=\{locked \|\| busyAction\}\s+className=\{`sf-stage0-option/);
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
