import assert from 'node:assert/strict';
import { existsSync, readFileSync } from 'node:fs';
import path from 'node:path';
import { fileURLToPath } from 'node:url';
import test from 'node:test';
import {
  capsuleHref,
  capsuleSwarmHref,
  navigationSection,
  factoryHref,
  plannerHref,
  readFactoryEntry,
  runHref,
} from '../src/features/factoryRuns/softwareFactoryNav.ts';

const ROOT = path.resolve(path.dirname(fileURLToPath(import.meta.url)), '..');
const en = JSON.parse(readFileSync(path.join(ROOT, 'src', 'i18n', 'locales', 'en.json'), 'utf8'));
const zh = JSON.parse(readFileSync(path.join(ROOT, 'src', 'i18n', 'locales', 'zh.json'), 'utf8'));

function flatten(obj, prefix = '', out = new Set()) {
  for (const [k, v] of Object.entries(obj)) {
    const key = prefix ? `${prefix}.${k}` : k;
    out.add(key);
    if (v && typeof v === 'object' && !Array.isArray(v)) flatten(v, key, out);
  }
  return out;
}

test('Software Factory and factoryPlanner translation keys match symmetrically between en and zh', () => {
  assert.equal(en.nav.softwareFactory, 'Software Factory');
  assert.equal(zh.nav.softwareFactory, '软件工厂');

  const enPlannerKeys = [...flatten(en.factoryPlanner, 'factoryPlanner')].sort();
  const zhPlannerKeys = [...flatten(zh.factoryPlanner, 'factoryPlanner')].sort();
  assert.deepEqual(zhPlannerKeys, enPlannerKeys);

  const enSfKeys = [...flatten(en.softwareFactory, 'softwareFactory')].sort();
  const zhSfKeys = [...flatten(zh.softwareFactory, 'softwareFactory')].sort();
  assert.deepEqual(zhSfKeys, enSfKeys);
});

test('SessionSidebar exposes separate Capsules and Software Factory entries', () => {
  const sidebar = readFileSync(path.join(ROOT, 'src', 'components', 'SessionSidebar', 'index.tsx'), 'utf8');
  const mainNavBlock = sidebar.slice(sidebar.indexOf('const mainNavItems'), sidebar.indexOf('export function SessionSidebar'));
  assert.match(mainNavBlock, /key:\s*'softwareFactory',\s*labelKey:\s*'nav\.softwareFactory'/);
  assert.doesNotMatch(sidebar, /\bWorkflow\b/);
  assert.match(mainNavBlock, /key:\s*'capabilityCapsules',\s*labelKey:\s*'nav\.capsules'/);
  assert.doesNotMatch(mainNavBlock, /key:\s*'(factoryRuns|planner)'/);
});

test('Capsules owns the library and both current and historical discovery links', () => {
  for (const hash of [capsuleHref(), capsuleHref('workbench'), capsuleSwarmHref('abc'), '#factory/capsule-swarm/abc']) {
    assert.equal(navigationSection(readFactoryEntry(hash)), 'capabilityCapsules');
  }
  assert.deepEqual(readFactoryEntry(capsuleSwarmHref('abc')), { view: 'capsuleSwarm', swarmRunId: 'abc' });
  assert.equal(navigationSection(readFactoryEntry(factoryHref('scheduler'))), 'softwareFactory');
});

test('Unified Software Factory navigation round-trips Stage 1, Stage 2, Stage 3, CC Library, and Run Inspector hashes', () => {
  assert.deepEqual(readFactoryEntry(factoryHref()), { view: 'softwareFactory', stage: 'intent' });
  assert.deepEqual(readFactoryEntry(factoryHref('intent', 'intent-20261130-abc')), {
    view: 'softwareFactory',
    stage: 'intent',
    intentId: 'intent-20261130-abc',
  });
  assert.deepEqual(readFactoryEntry(plannerHref('plan-20261130-xyz')), {
    view: 'softwareFactory',
    stage: 'planner',
    planId: 'plan-20261130-xyz',
  });
  assert.deepEqual(readFactoryEntry(plannerHref('plan-20261130-xyz', 'ablation')), {
    view: 'softwareFactory',
    stage: 'planner',
    planId: 'plan-20261130-xyz',
    tab: 'ablation',
  });
  assert.deepEqual(readFactoryEntry('#planner/legacy-plan-01'), {
    view: 'softwareFactory',
    stage: 'planner',
    planId: 'legacy-plan-01',
  });
  assert.deepEqual(readFactoryEntry(factoryHref('scheduler', '8a1b2c3d4e5f')), {
    view: 'softwareFactory',
    stage: 'scheduler',
    runId: '8a1b2c3d4e5f',
  });
  assert.deepEqual(readFactoryEntry(capsuleHref('expert_weight_cache')), {
    view: 'capabilityCapsules',
    capsule: 'expert_weight_cache',
  });
  assert.deepEqual(readFactoryEntry(runHref('run-123')), {
    view: 'factoryRuns',
    run: 'run-123',
    file: undefined,
  });
});

test('AblationTab and locale copy never expose B0 or T1 codenames', () => {
  const ablationTsx = readFileSync(
    path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'AblationTab.tsx'),
    'utf8',
  );
  for (const src of [ablationTsx, JSON.stringify(en.factoryPlanner.ablationTab), JSON.stringify(zh.factoryPlanner.ablationTab)]) {
    assert.doesNotMatch(src, /\b(B0|T1)\b/);
  }
});

test('WorkflowLibraryTab is removed and SoftwareFactoryPage wires Intent -> Planner -> Scheduler with zero workflow templates', () => {
  const wfPath = path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'WorkflowLibraryTab.tsx');
  assert.equal(existsSync(wfPath), false);
  const plannerPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'PlannerPage.tsx'), 'utf8');
  const plannerApi = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'plannerApi.ts'), 'utf8');
  const sfPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'SoftwareFactoryPage.tsx'), 'utf8');
  assert.doesNotMatch(plannerPage, /WorkflowLibraryTab|custom_workflow|slot_bindings|factory\.task-input\/1|MUSE_SPARK_816B_PRESET/);
  assert.doesNotMatch(plannerApi, /WorkflowChoice|distillWorkflow|workflowDetail|startCustom\b/);
  assert.match(plannerPage, /factoryPlanner\.decisions\.steps/);
  assert.match(plannerPage, /startCustomYaml/);
  assert.match(plannerPage, /factory-planner-send-to-scheduler/);
  assert.match(plannerApi, /export type PlanStep/);
  assert.match(plannerApi, /startFromIntent/);
  assert.match(sfPage, /IntentCompilerStage/);
  assert.match(sfPage, /SchedulerStage/);
  assert.equal('workflows' in en.factoryPlanner.tabs, false);
  assert.equal('workflowTab' in en.factoryPlanner, false);
});

test('AblationTab and locales render 3-way Old M1 vs M2 Static vs TLC-Verified comparison', () => {
  const ablationTsx = readFileSync(
    path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'AblationTab.tsx'),
    'utf8',
  );
  assert.match(en.factoryPlanner.ablationTab.title, /Old M1.*M2 Static.*TLC-Verified Planner/);
  assert.match(zh.factoryPlanner.ablationTab.title, /Old M1.*M2 Static.*TLC-Verified Planner/);
  assert.match(ablationTsx, /m1_legacy/);
  assert.match(ablationTsx, /m1_limitations/);
  assert.match(ablationTsx, /ablationReportUrl/);
  assert.match(en.factoryPlanner.handoff.title, /Sole Verified Output Ready: graph\.json/);
  assert.match(zh.factoryPlanner.handoff.title, /唯一可信输出已就绪：graph\.json/);
  assert.equal(en.factoryPlanner.downloadGraphJson, 'Download graph.json');
  assert.equal(zh.factoryPlanner.downloadGraphJson, '下载 graph.json');
});

test('Frontend i18n and Software Factory UI enforce 100% English rendering with zero CJK characters', () => {
  const i18nTs = readFileSync(path.join(ROOT, 'src', 'i18n', 'index.ts'), 'utf8');
  const sfPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'SoftwareFactoryPage.tsx'), 'utf8');
  const plannerPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'PlannerPage.tsx'), 'utf8');
  assert.match(i18nTs, /lng:\s*'en'/);
  assert.match(i18nTs, /fallbackLng:\s*'en'/);
  assert.match(sfPage, /getFixedT\('en'\)/);
  assert.match(sfPage, /changeLanguage\('en'\)/);
  assert.match(plannerPage, /getFixedT\('en'\)/);
  assert.doesNotMatch(sfPage, /[\u4e00-\u9fff]/);
  assert.doesNotMatch(plannerPage, /[\u4e00-\u9fff]/);
  assert.doesNotMatch(JSON.stringify(en.softwareFactory), /[\u4e00-\u9fff]/);
  assert.doesNotMatch(JSON.stringify(en.factoryPlanner), /[\u4e00-\u9fff]/);
});

test('Unified Studio and embedded PlannerPage preserve studio routes and guard absent top-level graph.tla', () => {
  const sfPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'SoftwareFactoryPage.tsx'), 'utf8');
  const plannerPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'PlannerPage.tsx'), 'utf8');

  // SoftwareFactoryPage never routes live planner runs via plannerHref(..., 'live')
  assert.doesNotMatch(sfPage, /plannerHref\([^)]*,\s*'live'\)/);
  assert.match(sfPage, /window\.location\.hash\s*=\s*factoryHref\('planner',\s*id\)/);
  assert.match(sfPage, /href=\{factoryHref\('planner',\s*detail\.source_plan_id\)\}/);

  // Embedded PlannerPage routes via planRunHref(id, embedded) -> factoryHref('planner', id)
  assert.match(plannerPage, /function planRunHref\(id:\s*string,\s*embedded\?:\s*boolean\)/);
  assert.doesNotMatch(plannerPage, /window\.location\.hash\s*=\s*plannerHref\(id,\s*'live'\)/);
  assert.doesNotMatch(plannerPage, /href=\{plannerHref\(run\.id,\s*'live'\)\}/);

  // Guard GraphTlaInspector against missing top-level graph.tla while exposing per-round Graph.tla & Decision Footage
  assert.match(plannerPage, /detail\.outputs\['graph\.tla'\]\s*&&\s*detail\.graph_tla_info\?\.present/);
  assert.match(plannerPage, /show\('tla'\)/);
  assert.match(plannerPage, /factory-planner-download-footage/);

  // Slash-prefixed studio hashes also resolve cleanly
  assert.deepEqual(readFactoryEntry('#/software-factory/planner/plan-20261130-xyz'), {
    view: 'softwareFactory',
    stage: 'planner',
    planId: 'plan-20261130-xyz',
  });

  // Trailing slashes, legacy ?intent=, and planner-only tab=ablation resolve cleanly
  assert.deepEqual(readFactoryEntry('#software-factory/planner/'), {
    view: 'softwareFactory',
    stage: 'planner',
  });
  assert.deepEqual(readFactoryEntry('#factory/planner?intent=intent-42'), {
    view: 'softwareFactory',
    stage: 'planner',
    intentId: 'intent-42',
  });
  assert.deepEqual(readFactoryEntry('#software-factory/intent?tab=ablation'), {
    view: 'softwareFactory',
    stage: 'intent',
  });
  assert.deepEqual(readFactoryEntry('#software-factory/planner?tab=ablation'), {
    view: 'softwareFactory',
    stage: 'planner',
    tab: 'ablation',
  });

  // Awaiting-CC resume flow is wired in PlannerPage and plannerApi
  assert.match(plannerPage, /plannerApi\.resume\(/);
  assert.match(plannerPage, /factory-planner-resume-btn/);
});

test('Dynamic CC count, Planner bundle download, port 5175, and 1280px Codex badge guard', () => {
  const plannerPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'PlannerPage.tsx'), 'utf8');
  const plannerCss = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'planner.css'), 'utf8');
  const viteConfig = readFileSync(path.join(ROOT, 'vite.config.ts'), 'utf8');

  assert.doesNotMatch(JSON.stringify(en.softwareFactory), /70-CC/);
  assert.doesNotMatch(JSON.stringify(zh.softwareFactory), /70 胶囊|70 个/);
  assert.match(en.softwareFactory.stages.planner.subtitle, /\{\{catalogLabel\}\}/);
  assert.match(en.softwareFactory.scheduler.description, /\{\{catalogLabel\}\}/);
  assert.match(plannerPage, /factory-planner-download-bundle/);
  assert.match(plannerPage, /planner-codex-header/);
  assert.match(plannerCss, /\.planner-codex-header\s*\{[\s\S]*?flex-wrap:\s*wrap/);
  assert.match(viteConfig, /portFromEnv\('FRONTEND_PORT',\s*5175\)/);
});

test('One-Click E2E auto-run, 4 official Auto-Fill task chips, live scheduler mode, and final deliverables UI', () => {
  const sfPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'SoftwareFactoryPage.tsx'), 'utf8');
  const sfApi = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'softwareFactoryApi.ts'), 'utf8');
  const plannerPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'planner', 'PlannerPage.tsx'), 'utf8');

  for (const taskId of [
    '6-compose-ttft-features',
    'muse-nvfp4-preload',
    'muse-q2-ttft-v2',
    'star-deepseek-v2',
    'mimo-mxfp4-spark-improve',
  ]) {
    assert.match(sfPage, new RegExp(taskId));
  }
  assert.match(sfPage, /sf-intent-autofill-/);
  assert.match(sfPage, /sf-intent-one-click-e2e-btn/);
  assert.match(sfPage, /sf-scheduler-mode-select/);
  assert.match(sfPage, /sf-scheduler-final-outputs/);
  assert.match(sfPage, /sf-final-release/);
  assert.match(sfPage, /sf-final-lab-report/);
  assert.match(sfPage, /sf-final-audit-links/);
  assert.match(sfPage, /schedulerApi\.startController/);
  assert.match(plannerPage, /autoLaunchedPlanId/);
  assert.match(sfApi, /mode:\s*SchedulerMode\s*=\s*'live'/);
  assert.match(sfApi, /runRecordUrl/);
  assert.match(sfApi, /environment:\s*\(\)\s*=>\s*fetchJson<SchedulerEnvironment>\('\/api\/factory\/scheduler',\s*'\/environment'\)/);
});

test('Stage 1 hides green zero-findings badge and verified banner copy on schema_only presets', () => {
  const sfPage = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'SoftwareFactoryPage.tsx'), 'utf8');
  const sfApi = readFileSync(path.join(ROOT, 'src', 'features', 'factoryRuns', 'softwareFactoryApi.ts'), 'utf8');
  assert.match(sfApi, /verification\?:\s*'schema_only'\s*\|\s*null;/);
  assert.match(sfApi, /record:\s*\(JsonRecord\s*&\s*\{\s*source\?:\s*string\s*\|\s*null\s*\}\)\s*\|\s*null;/);
  assert.doesNotMatch(sfApi, /^\s*findings\?:/m);
  assert.match(
    sfPage,
    /const\s+isSchemaOnly\s*=\s*[\s\S]{0,120}detail\.status\.verification\s*===\s*'schema_only'\s*\|\|\s*\(!detail\.status\.verification\s*&&\s*detail\.record\?\.source\s*===\s*'shipped_contract'\)/,
  );
  assert.match(
    sfPage,
    /detail\.status\.state\s*===\s*'succeeded'\s*&&\s*!isSchemaOnly[\s\S]{0,200}sf-intent-zero-findings/,
  );
  assert.match(
    sfPage,
    /detail\.status\.state\s*===\s*'succeeded'\s*&&\s*isSchemaOnly[\s\S]{0,200}planner-badge is-warn[\s\S]{0,120}sf-intent-schema-only/,
  );
  assert.match(
    sfPage,
    /sf-intent-handoff-banner[\s\S]{0,300}isSchemaOnly[\s\S]{0,160}handoffSchemaOnlyTitle[\s\S]{0,300}isSchemaOnly[\s\S]{0,160}handoffSchemaOnlySubtitle/,
  );
  for (const key of ['schemaOnly', 'handoffVerifiedTitle', 'handoffVerifiedSubtitle', 'handoffSchemaOnlyTitle', 'handoffSchemaOnlySubtitle']) {
    assert.ok(en.softwareFactory.intent[key], `missing en key ${key}`);
    assert.ok(zh.softwareFactory.intent[key], `missing zh key ${key}`);
  }
  assert.doesNotMatch(en.softwareFactory.intent.handoffSchemaOnlyTitle, /Verified & Ready/i);
  assert.doesNotMatch(en.softwareFactory.intent.handoffSchemaOnlySubtitle, /16\/16.*passed/i);
});



