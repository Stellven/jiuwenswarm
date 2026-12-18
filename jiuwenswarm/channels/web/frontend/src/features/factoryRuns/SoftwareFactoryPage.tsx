import { useCallback, useEffect, useMemo, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Download,
  ExternalLink,
  Layers,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  Sparkles,
  Zap,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import { getApiBase } from '../../utils/env';
import type { JsonRecord } from './api';
import { FactoryRunsPage } from './FactoryRunsPage';
import { capsuleApi, type CapsuleCard } from './cc/capsuleApi';
import {
  capsuleHref,
  cockpitHref,
  factoryHref,
  plannerHref,
  runHref,
  type FactoryEntry,
  type FactoryStage,
} from './softwareFactoryNav';
import { CockpitShell } from './cockpit/CockpitShell';
import { OptimizeMyModelView } from './cockpit/OptimizeMyModelView';
import { AblationTab } from './planner/AblationTab';
import { PlannerPage } from './planner/PlannerPage';
import { plannerApi, type PlanDetail, type PlanSummary } from './planner/plannerApi';
import {
  MAX_UPLOAD_FILE_BYTES,
  MAX_UPLOAD_TOTAL_BYTES,
  frontierNodeId,
  intentApi,
  schedulerApi,
  uploadFile,
  type FinalizeNodeResponse,
  type HttpError,
  type IntentDetail,
  type IntentEnvironment,
  type IntentPreset,
  type IntentWorkspaceResources,
  documentRoles,
  datasetRoles,
  codeRoles,
  type IntentSummary,
  type ScheduledNodeView,
  type ScheduledRunDetail,
  type ScheduledRunSummary,
  type SchedulerEnvironment,
  type SchedulerMode,
} from './softwareFactoryApi';
import { GraphViewer } from './views/GraphViewer';
import { detectGraph } from './views/graphModel';
import { Stage0IntakePanel } from './Stage0IntakePanel';
import { stage0Api, type Stage0TargetsResponse } from './stage0Api';
import { nextPollDelayMs } from './stage0Model';
import './factoryRuns.css';
import './planner/planner.css';
import './softwareFactory.css';

const LIVE_INTENT = new Set(['pending', 'running']);
const MAX_INTENT_DELIVERIES = 4096;

function parseOptionalDeliveryBound(
  raw: string,
  fieldName: 'min_deliveries' | 'max_deliveries',
): number | undefined {
  const trimmed = raw.trim();
  if (!trimmed) return undefined;
  if (!/^\d+$/.test(trimmed)) {
    throw new Error(`${fieldName} must be an integer between 1 and ${MAX_INTENT_DELIVERIES}`);
  }
  const value = Number(trimmed);
  if (!Number.isSafeInteger(value) || value < 1 || value > MAX_INTENT_DELIVERIES) {
    throw new Error(`${fieldName} must be between 1 and ${MAX_INTENT_DELIVERIES}`);
  }
  return value;
}

function parseOptionalDimensionShape(raw: string): string | undefined {
  const trimmed = raw.trim();
  if (!trimmed) return undefined;
  if (trimmed.toLowerCase() === 'auto') return 'auto';
  const parts = trimmed.split(/\s*(?:[xX×]|\s+)\s*/).filter(Boolean);
  if (parts.length >= 2 && parts.length <= 8 && parts.every((p) => /^[1-9]\d*$/.test(p))) {
    const product = parts.reduce((acc, p) => acc * Number(p), 1);
    if (Number.isSafeInteger(product) && product >= 1 && product <= MAX_INTENT_DELIVERIES) {
      return parts.join('x');
    }
    throw new Error(`dimension_shape total combinations must be between 1 and ${MAX_INTENT_DELIVERIES}`);
  }
  throw new Error('dimension_shape must be "auto" or positive integers like CxDxR (e.g. 4x2x2 or auto)');
}

function mergeOfficialPresets(serverPresets: IntentPreset[]): IntentPreset[] {
  const seen = new Set(serverPresets.map((p) => p.id));
  const extras = DEFAULT_OFFICIAL_PRESETS.filter((p) => p.source === 'prompt_preset' && !seen.has(p.id));
  return [...serverPresets, ...extras];
}

const DEFAULT_OFFICIAL_PRESETS: IntentPreset[] = [
  {
    id: '6-compose-ttft-features',
    slug: '6-compose-ttft-features',
    title: '6-Compose TTFT Features (Residency + Prefetch + Telemetry)',
    source: 'shipped_contract',
    text: 'Combine three optional changes into one llama.cpp candidate build to reduce Muse Spark Open TTFT on DGX Spark: add a preloaded list to residency-policy, add best-effort warming ahead of need to expert-fetch, and add a runtime event recorder to telemetry, with byte-identical fallback when all switches are off.',
    objective:
      'Combine three optional changes into one llama.cpp candidate build to reduce Muse Spark Open TTFT on DGX Spark: add a preloaded list to residency-policy, add best-effort warming ahead of need to expert-fetch, and add a runtime event recorder to telemetry, with byte-identical fallback when all switches are off.',
    target: 'spec/muse-spark-open-on-dgx-spark/target',
    repo: 'https://github.com/ggml-org/llama.cpp',
    revision: '9048bad8d6e3a0f9f1726e238e451181c7e02613',
  },
  {
    id: 'muse-nvfp4-preload',
    slug: 'muse-nvfp4-preload',
    title: 'Muse NVFP4 Startup Expert Preload',
    source: 'compiler_example',
    text: 'Reduce Muse Spark Open TTFT on DGX Spark by preloading top offline-ranked NVFP4 experts into a bounded resident cache in llama.cpp before token generation, with byte-identical fallback when disabled.',
    objective:
      'Reduce Muse Spark Open TTFT on DGX Spark by preloading top offline-ranked NVFP4 experts into a bounded resident cache in llama.cpp before token generation, with byte-identical fallback when disabled.',
    target: 'spec/muse-spark-open-on-dgx-spark/target',
    repo: 'https://github.com/ggml-org/llama.cpp',
    revision: '9048bad8d6e3a0f9f1726e238e451181c7e02613',
  },
  {
    id: 'muse-q2-ttft-v2',
    slug: 'muse-q2-ttft-v2',
    title: 'Muse Q2 TTFT v2 (NVFP4 Reader + Weight Pack + Residency)',
    source: 'shipped_contract',
    text: 'Reduce Muse Spark Open TTFT on DGX Spark by integrating the NVFP4 safetensors reader, expert scale wiring, weight pack compiler, and bounded residency cache in llama.cpp at the pinned revision, preserving parity when disabled.',
    objective:
      'Reduce Muse Spark Open TTFT on DGX Spark by integrating the NVFP4 safetensors reader, expert scale wiring, weight pack compiler, and bounded residency cache in llama.cpp at the pinned revision, preserving parity when disabled.',
    target: 'spec/muse-spark-open-on-dgx-spark/target',
    repo: 'https://github.com/ggml-org/llama.cpp',
    revision: '9048bad8d6e3a0f9f1726e238e451181c7e02613',
  },
  {
    id: 'star-deepseek-v2',
    slug: 'star-deepseek-v2',
    title: 'Star DeepSeek v2 (5-Part Multi-Capability Composition)',
    source: 'shipped_contract',
    text: 'Compose residency-policy, expert-fetch, telemetry, placement, and batch-layout optimizations for DeepSeek-V2 on DGX Spark in llama.cpp at the pinned commit with independent feature flags and strict parity fallback.',
    objective:
      'Compose residency-policy, expert-fetch, telemetry, placement, and batch-layout optimizations for DeepSeek-V2 on DGX Spark in llama.cpp at the pinned commit with independent feature flags and strict parity fallback.',
    target: 'spec/muse-spark-open-on-dgx-spark/target',
    repo: 'https://github.com/ggml-org/llama.cpp',
    revision: '9048bad8d6e3a0f9f1726e238e451181c7e02613',
  },
  {
    id: 'mimo-mxfp4-spark-improve',
    slug: 'mimo-mxfp4-spark-improve',
    title: 'MiMo-V2.6-Flash MXFP4 Improve (Open Means)',
    source: 'shipped_contract',
    text: 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark',
    objective: 'Improve MiMo-V2.6-Flash-MOPD MXFP4 inference on one DGX Spark',
    target: 'spec/mimo-mxfp4-on-dgx-spark/target',
    repo: 'https://github.com/ggml-org/llama.cpp',
    revision: '9048bad8d6e3a0f9f1726e238e451181c7e02613',
  },
  {
    id: 'granite-4-0-h-tiny-bluezone-cdr',
    slug: 'granite-4-0-h-tiny-bluezone-cdr',
    title: 'Granite-4.0-H-Tiny on Bluezone (bluezone-sm89, 2× RTX 4080 SUPER)',
    source: 'prompt_preset',
    text: 'Optimize our llama.cpp inference engine for Granite-4.0-H-Tiny on Bluezone (bluezone-sm89, 2× RTX 4080 SUPER) to maximize decode throughput while minimizing peak VRAM and preserving greedy output parity on lossless f16 KV cache (and output quality on quantized KV cache). Keep every optimization off by default behind opt-in switches across Compute, Data, and Runtime combinations, and start from baseline llama.cpp.',
    objective:
      'Optimize our llama.cpp inference engine for Granite-4.0-H-Tiny on Bluezone (bluezone-sm89, 2× RTX 4080 SUPER) to maximize decode throughput while minimizing peak VRAM and preserving greedy output parity on lossless f16 KV cache (and output quality on quantized KV cache). Keep every optimization off by default behind opt-in switches across Compute, Data, and Runtime combinations, and start from baseline llama.cpp.',
    target: 'spec/granite-4.0-h-tiny-on-bluezone-sm89/target',
    repo: 'https://github.com/ggml-org/llama.cpp',
    revision: '9048bad8d6e3a0f9f1726e238e451181c7e02613',
    dimension_shape: 'auto',
  },
];

function shortDigest(raw?: string | null, chars = 16): string {
  if (!raw) return '—';
  const cleaned = raw.startsWith('sha256:') ? raw.slice(7) : raw;
  return cleaned.length > chars ? `${cleaned.slice(0, chars)}…` : cleaned;
}

function apiAssetHref(relOrUrl?: string | null): string | undefined {
  if (!relOrUrl) return undefined;
  if (relOrUrl.startsWith('http://') || relOrUrl.startsWith('https://') || relOrUrl.startsWith('#')) {
    return relOrUrl;
  }
  return `${getApiBase()}${relOrUrl}`;
}

export function SoftwareFactoryPage({ entry }: { entry?: FactoryEntry }) {
  const { i18n } = useTranslation();
  const t = useMemo(() => i18n.getFixedT('en'), [i18n]);
  const [autoChain, setAutoChain] = useState(false);
  const autoChainRef = useRef(false);
  const [capsulesCount, setCapsulesCount] = useState<number | null>(null);
  const catalogLabel = capsulesCount ? `${capsulesCount}-CC` : 'CC';
  const showsStudioNavigation = entry?.view !== 'cockpit' && entry?.view !== 'optimize';

  const updateAutoChain = useCallback((next: boolean) => {
    autoChainRef.current = next;
    setAutoChain(next);
  }, []);

  useEffect(() => {
    if (i18n.resolvedLanguage !== 'en') {
      void i18n.changeLanguage('en');
    }
  }, [i18n]);

  // Handoff memory across Stage 1 -> Stage 2 -> Stage 3
  const [handoffIntentId, setHandoffIntentId] = useState<string | undefined>(
    entry?.view === 'softwareFactory' ? entry.intentId : undefined,
  );
  const [handoffContractYaml, setHandoffContractYaml] = useState<string | undefined>(undefined);
  const [handoffPlanId, setHandoffPlanId] = useState<string | undefined>(
    entry?.view === 'softwareFactory' ? entry.planId : undefined,
  );
  const [autoLaunchedPlanId, setAutoLaunchedPlanId] = useState<string | undefined>(undefined);
  const [handoffPlanSucceeded, setHandoffPlanSucceeded] = useState(false);
  const [schedulerHandoffNotice, setSchedulerHandoffNotice] = useState<string>('');

  useEffect(() => {
    if (!showsStudioNavigation) return;
    const controller = new AbortController();
    void capsuleApi
      .catalog(controller.signal, false)
      .then((res) => {
        if (res.capsules.length > 0) setCapsulesCount(res.capsules.length);
      })
      .catch(() => {});
    return () => controller.abort();
  }, [showsStudioNavigation]);

  useEffect(() => {
    if (entry?.view === 'softwareFactory') {
      if (entry.intentId) setHandoffIntentId(entry.intentId);
      if (entry.planId) setHandoffPlanId(entry.planId);
    }
  }, [entry]);

  // Determine active surface: pipeline stage vs utility view
  const activeUtility = useMemo(() => {
    if (entry?.view === 'factoryRuns') return 'inspector';
    if (entry?.view === 'softwareFactory' && entry.tab === 'ablation') return 'ablation';
    return 'pipeline';
  }, [entry]);

  const activeStage: FactoryStage = useMemo(() => {
    if (entry?.view === 'softwareFactory') return entry.stage;
    return 'intent';
  }, [entry]);

  const activeTraceRef = useMemo(() => {
    const sfEntry = entry?.view === 'softwareFactory' ? entry : undefined;
    if (activeStage === 'scheduler') {
      return sfEntry?.runId ?? handoffPlanId ?? handoffIntentId;
    }
    if (activeStage === 'planner') {
      return sfEntry?.planId ?? handoffPlanId ?? handoffIntentId;
    }
    return sfEntry?.intentId ?? handoffIntentId ?? handoffPlanId;
  }, [activeStage, entry, handoffIntentId, handoffPlanId]);

  const goStage = useCallback((stage: FactoryStage, id?: string) => {
    window.location.hash = factoryHref(stage, id);
  }, []);

  const handleIntentContinue = useCallback(
    async (intentId: string, contractYaml?: string | null, forceAutoStart = false) => {
      setHandoffIntentId(intentId);
      if (contractYaml) setHandoffContractYaml(contractYaml);
      if (forceAutoStart || autoChainRef.current) {
        try {
          const { id } = await plannerApi.startFromIntent(intentId);
          setHandoffPlanId(id);
          setAutoLaunchedPlanId(id);
          setHandoffPlanSucceeded(false);
          window.location.hash = factoryHref('planner', id);
          return;
        } catch {
          // Fall back to opening Stage 2 pre-populated with the upstream intent
        }
      }
      window.location.hash = `${factoryHref('planner')}?intent=${encodeURIComponent(intentId)}`;
    },
    [],
  );

  const handleSendToScheduler = useCallback(
    async (
      planId: string,
      detail?: PlanDetail,
      options?: { mode?: SchedulerMode; autoStartController?: boolean },
    ) => {
      setHandoffPlanId(planId);
      setSchedulerHandoffNotice('');
      const sourceIntent = detail?.status.intent_run_id ?? handoffIntentId;
      const desiredMode: SchedulerMode = options?.mode ?? 'live';
      const shouldStartController = options?.autoStartController ?? autoChainRef.current;
      try {
        const res = await schedulerApi.initFromPlan(planId, sourceIntent, desiredMode, desiredMode === 'live');
        if (shouldStartController) {
          try {
            await schedulerApi.startController(res.run_id);
          } catch (startErr) {
            setSchedulerHandoffNotice(
              `Scheduled run ${res.run_id} initialized (${desiredMode}), but automatic Controller.run could not start immediately: ${
                startErr instanceof Error ? startErr.message : String(startErr)
              }`,
            );
          }
        }
        window.location.hash = factoryHref('scheduler', res.run_id);
      } catch (initErr) {
        setSchedulerHandoffNotice(
          initErr instanceof Error ? initErr.message : String(initErr),
        );
        window.location.hash = `${factoryHref('scheduler')}?plan=${encodeURIComponent(planId)}`;
      }
    },
    [handoffIntentId],
  );

  const handlePlanSucceeded = useCallback(
    (planId: string, detail: PlanDetail) => {
      setHandoffPlanId(planId);
      setHandoffPlanSucceeded(true);
      if (autoChainRef.current) {
        void handleSendToScheduler(planId, detail, { mode: 'live', autoStartController: true });
      }
    },
    [handleSendToScheduler],
  );

  const renderEmbeddedStage = useCallback(
    (stage: 'intent' | 'planner' | 'scheduler') => {
      if (stage === 'intent') {
        return (
          <IntentCompilerStage
            selectedId={handoffIntentId}
            autoChain={autoChain}
            onEnableAutoChain={() => updateAutoChain(true)}
            onContinueToPlanner={handleIntentContinue}
          />
        );
      }
      if (stage === 'planner') {
        return (
          <PlannerPage
            embedded
            plan={handoffPlanId}
            upstreamIntentId={handoffIntentId}
            upstreamContractYaml={handoffContractYaml}
            autoLaunchedPlanId={autoLaunchedPlanId}
            onPlanStarted={(id) => {
              setHandoffPlanId(id);
              setAutoLaunchedPlanId(id);
              setHandoffPlanSucceeded(false);
            }}
            onPlanSucceeded={handlePlanSucceeded}
            onSendToScheduler={(id, detail) =>
              void handleSendToScheduler(id, detail, {
                mode: 'live',
                autoStartController: autoChainRef.current,
              })
            }
          />
        );
      }
      return (
        <SchedulerStage
          selectedRunId={undefined}
          incomingPlanId={handoffPlanId}
          incomingIntentId={handoffIntentId}
          handoffNotice={schedulerHandoffNotice}
        />
      );
    },
    [
      autoChain,
      autoLaunchedPlanId,
      handleIntentContinue,
      handlePlanSucceeded,
      handleSendToScheduler,
      handoffContractYaml,
      handoffIntentId,
      handoffPlanId,
      schedulerHandoffNotice,
      updateAutoChain,
    ],
  );

  if (entry?.view === 'optimize') {
    return (
      <OptimizeMyModelView
        onOpenDevCockpit={() => {
          window.location.hash = cockpitHref('overview');
        }}
      />
    );
  }

  if (entry?.view === 'cockpit') {
    return (
      <CockpitShell
        initialLoop={entry.loop}
        initialSub={entry.sub}
        initialTrace={entry.trace}
        renderFactoryStage={renderEmbeddedStage}
      />
    );
  }

  return (
    <div
      className="sf-studio"
      data-testid="software-factory-page"
      data-appearance="light"
    >
      <header className="sf-header" data-testid="software-factory-header">
        <div className="sf-brand">
          <div className="sf-brand-title">
            <Layers size={17} aria-hidden />
            <span>{t('softwareFactory.title')}</span>
          </div>
          <span className="sf-brand-subtitle">{t('softwareFactory.subtitle')}</span>
        </div>

        <nav className="sf-stage-bar" aria-label="Software Factory Pipeline Stages" data-testid="software-factory-stepper">
          <button
            type="button"
            className={`sf-stage-pill ${activeUtility === 'pipeline' && activeStage === 'intent' ? 'is-active' : ''} ${handoffIntentId ? 'is-done' : ''}`}
            onClick={() => goStage('intent', handoffIntentId)}
            data-testid="sf-stage-tab-intent"
          >
            <span className="sf-stage-num">{handoffIntentId ? '✓' : t('softwareFactory.stages.intent.num')}</span>
            <span className="sf-stage-copy">
              <strong>{t('softwareFactory.stages.intent.title')}</strong>
              <small>{t('softwareFactory.stages.intent.subtitle')}</small>
            </span>
          </button>

          <span className="sf-stage-arrow" aria-hidden>→</span>

          <button
            type="button"
            className={`sf-stage-pill ${activeUtility === 'pipeline' && activeStage === 'planner' ? 'is-active' : ''} ${handoffPlanSucceeded ? 'is-done' : ''}`}
            onClick={() => goStage('planner', handoffPlanId)}
            data-testid="sf-stage-tab-planner"
          >
            <span className="sf-stage-num">{handoffPlanSucceeded ? '✓' : t('softwareFactory.stages.planner.num')}</span>
            <span className="sf-stage-copy">
              <strong>{t('softwareFactory.stages.planner.title')}</strong>
              <small>{t('softwareFactory.stages.planner.subtitle', { catalogLabel })}</small>
            </span>
          </button>

          <span className="sf-stage-arrow" aria-hidden>→</span>

          <button
            type="button"
            className={`sf-stage-pill ${activeUtility === 'pipeline' && activeStage === 'scheduler' ? 'is-active' : ''}`}
            onClick={() => goStage('scheduler', entry?.view === 'softwareFactory' ? entry.runId : undefined)}
            data-testid="sf-stage-tab-scheduler"
          >
            <span className="sf-stage-num">{t('softwareFactory.stages.scheduler.num')}</span>
            <span className="sf-stage-copy">
              <strong>{t('softwareFactory.stages.scheduler.title')}</strong>
              <small>{t('softwareFactory.stages.scheduler.subtitle')}</small>
            </span>
          </button>
        </nav>

        <div className="sf-utility-bar">
          <label
            className="sf-autochain-toggle"
            title="Automatically run Stage 1 -> Stage 2 -> Stage 3 (live mode + Controller.run) end-to-end"
          >
            <input
              type="checkbox"
              checked={autoChain}
              onChange={(e) => updateAutoChain(e.target.checked)}
              data-testid="sf-autochain-checkbox"
            />
            <Sparkles size={13} aria-hidden />
            <span>{t('softwareFactory.autoChain')}</span>
          </label>

          <a
            href={cockpitHref('overview')}
            className="sf-util-btn"
            data-testid="sf-util-cockpit"
          >
            {t('softwareFactory.views.cockpit')}
          </a>
          {activeTraceRef && (
            <a
              href={cockpitHref('overview', { trace: activeTraceRef })}
              className="sf-util-btn"
              title={`Trace ${activeTraceRef} across Loop 1 -> Loop 2 -> Loop 3 in the unified Cockpit`}
              data-testid="sf-track-in-cockpit"
            >
              <span>Track {shortDigest(activeTraceRef, 12)} →</span>
            </a>
          )}
          <a
            href={plannerHref(handoffPlanId, 'ablation')}
            className={`sf-util-btn ${activeUtility === 'ablation' ? 'is-active' : ''}`}
            data-testid="sf-util-ablation"
          >
            {t('softwareFactory.views.ablation')}
          </a>
          <a
            href={runHref()}
            className={`sf-util-btn ${activeUtility === 'inspector' ? 'is-active' : ''}`}
            data-testid="sf-util-inspector"
          >
            {t('softwareFactory.views.inspector')}
          </a>
        </div>
      </header>

      <div className="sf-body">
        {activeUtility === 'inspector' && (
          <FactoryRunsPage entry={entry?.view === 'factoryRuns' ? entry : undefined} />
        )}
        {activeUtility === 'ablation' && (
          <div style={{ padding: '20px 24px', overflow: 'auto' }}>
            <AblationTab />
          </div>
        )}
        {activeUtility === 'pipeline' && activeStage === 'intent' && (
          <IntentCompilerStage
            selectedId={entry?.view === 'softwareFactory' ? entry.intentId : undefined}
            autoChain={autoChain}
            onEnableAutoChain={() => updateAutoChain(true)}
            onContinueToPlanner={handleIntentContinue}
          />
        )}
        {activeUtility === 'pipeline' && activeStage === 'planner' && (
          <PlannerPage
            embedded
            plan={entry?.view === 'softwareFactory' ? entry.planId : handoffPlanId}
            upstreamIntentId={entry?.view === 'softwareFactory' ? (entry.intentId ?? handoffIntentId) : handoffIntentId}
            upstreamContractYaml={handoffContractYaml}
            autoLaunchedPlanId={autoLaunchedPlanId}
            onPlanStarted={(id) => {
              setHandoffPlanId(id);
              setAutoLaunchedPlanId(id);
              setHandoffPlanSucceeded(false);
            }}
            onPlanSucceeded={handlePlanSucceeded}
            onSendToScheduler={(id, detail) =>
              void handleSendToScheduler(id, detail, {
                mode: 'live',
                autoStartController: autoChainRef.current,
              })
            }
          />
        )}
        {activeUtility === 'pipeline' && activeStage === 'scheduler' && (
          <SchedulerStage
            selectedRunId={entry?.view === 'softwareFactory' ? entry.runId : undefined}
            incomingPlanId={entry?.view === 'softwareFactory' ? (entry.planId ?? handoffPlanId) : handoffPlanId}
            incomingIntentId={handoffIntentId}
            handoffNotice={schedulerHandoffNotice}
          />
        )}
      </div>
    </div>
  );
}

type Attachment = { file: File; role: string; need: string };
const resourceKey = 'softwareFactory.intent.resources.';

function ResourcePicker({
  group,
  files,
  onChange,
}: {
  group: 'docs' | 'datasets';
  files: Attachment[];
  onChange: (files: Attachment[]) => void;
}) {
  const { i18n } = useTranslation();
  const t = i18n.getFixedT('en');
  const docs = group === 'docs';
  const roles = docs ? documentRoles : datasetRoles;
  const testId = 'factory-runs-intent-' + group;
  function update(index: number, change: Partial<Attachment>) {
    onChange(files.map((entry, i) => (i === index ? { ...entry, ...change } : entry)));
  }
  return (
    <fieldset className="sf-resource-group" data-testid={testId}>
      <legend>{t(resourceKey + group)}</legend>
      <input
        type="file"
        multiple
        accept={docs ? '.md,.txt,.pdf' : '.jsonl,.json,.csv,.txt'}
        aria-label={t(resourceKey + group)}
        data-testid={testId + '-input'}
        onChange={(e) => {
          const names = new Set(files.map(({ file }) => file.name.toLowerCase()));
          const added = Array.from(e.target.files ?? []).filter((file) => !names.has(file.name.toLowerCase()));
          onChange([...files, ...added.map((file) => ({ file, role: roles[0], need: '' }))]);
          e.target.value = '';
        }}
      />
      {files.map(({ file, role, need }, index) => (
        <div className="sf-resource-attachment" key={file.name} data-testid={testId + '-item'}>
          <strong>{file.name}</strong> <small>{t(resourceKey + 'bytes', { count: file.size })}</small>
          <label className="factory-planner-field">
            <span>{t(resourceKey + 'role')}</span>
            <select
              value={role}
              onChange={(e) => update(index, { role: e.target.value })}
              data-testid={testId + '-role'}
            >
              {roles.map((r) => (
                <option key={r}>{r}</option>
              ))}
            </select>
          </label>
          {!docs && (
            <label className="factory-planner-field">
              <span>{t(resourceKey + 'need')}</span>
              <input
                value={need}
                placeholder="N-ranking"
                data-testid={testId + '-need'}
                onChange={(e) => update(index, { need: e.target.value })}
              />
            </label>
          )}
          <button
            type="button"
            className="planner-btn"
            data-testid={testId + '-remove'}
            aria-label={t(resourceKey + 'removeFile', { name: file.name })}
            onClick={() => onChange(files.filter((_, i) => i !== index))}
          >
            {t(resourceKey + 'remove')}
          </button>
        </div>
      ))}
    </fieldset>
  );
}

function formatRoundErrors(errors: unknown): string {
  if (typeof errors === 'string') return errors.trim();
  if (errors && typeof errors === 'object' && Object.keys(errors).length > 0) {
    return JSON.stringify(errors, null, 2);
  }
  return '';
}

function IntentResourceDetails({ detail }: { detail: IntentDetail }) {
  const { i18n } = useTranslation();
  const t = i18n.getFixedT('en');
  const { documents = [], datasets = [], code_dir: code } = detail.workspace_resources ?? {};
  const codeDigest = code?.tree_or_diff_sha256 || code?.manifest_sha256;
  const files: NonNullable<IntentWorkspaceResources['datasets']> = [...documents, ...datasets];
  const calls = detail.tool_calls ?? [];
  const rounds = new Map(detail.rounds.map((round) => [round.round, round]));
  const numbers = [...new Set([...rounds.keys(), ...calls.map((call) => call.round)])].sort((a, b) => a - b);
  return (
    <>
      {Boolean(files.length || code) && (
        <section className="sf-card sf-resources" data-testid="factory-runs-intent-resource-summary">
          <h3>{t(resourceKey + 'title')}</h3>
          {files.map((file) => (
            <div key={file.id} className="sf-resource-row">
              <strong>{file.id}</strong>{' '}
              <span>
                {file.role} · {file.format}
              </span>
              {file.size_bytes != null && <small>{t(resourceKey + 'bytes', { count: file.size_bytes })}</small>}
              {file.record_count != null && <small>{t(resourceKey + 'records', { count: file.record_count })}</small>}
              {file.sha256 && <code title={file.sha256}>{file.sha256.slice(0, 12)}</code>}
              {file.satisfies_need && <code>{file.satisfies_need}</code>}
              {(file.usage_scope === 'smoke_only' || file.usage_scope === 'partial' || file.is_smoke_fixture) && (
                <strong className="sf-resource-warning" data-testid="factory-runs-intent-scope-warning">
                  {t(resourceKey + (file.usage_scope === 'partial' ? 'partial' : 'smoke'))}
                </strong>
              )}
              {file.scope_note && <p>{file.scope_note}</p>}
            </div>
          ))}
          {code && (
            <div className="sf-resource-row">
              <strong>{code.id}</strong> {code.role}
              {codeDigest && <code>{codeDigest.slice(0, 12)}</code>}
              {code.dirty && <span className="sf-resource-warning">{t(resourceKey + 'dirty')}</span>}
            </div>
          )}
        </section>
      )}
      {numbers.length > 0 && (
        <section className="sf-card sf-resources" data-testid="factory-runs-intent-tool-trace">
          <h3>{t(resourceKey + 'trace')}</h3>
          {numbers.map((number) => {
            const round = rounds.get(number);
            const errors = round?.passed === false ? formatRoundErrors(round.errors) : '';
            const roundCalls = round?.tool_calls?.length ? round.tool_calls : calls.filter((c) => c.round === number);
            return (
              <div key={number} className="sf-resource-round">
                <strong>{t(resourceKey + 'round', { number })}</strong> · {round?.layer ?? t(resourceKey + 'running')}
                {round?.passed != null && <span> · {t(resourceKey + (round.passed ? 'passed' : 'failed'))}</span>}
                {errors && (
                  <details className="sf-resource-tool" data-testid="factory-runs-intent-round-errors">
                    <summary>{t('common.error')}</summary>
                    <pre className="sf-code-block">{errors}</pre>
                  </details>
                )}
                {roundCalls.map((call, index) => (
                  <details key={index} className="sf-resource-tool" data-testid="factory-runs-intent-tool">
                    <summary>
                      <span className={'planner-badge ' + (call.ok ? 'is-good' : 'is-bad')}>
                        {t(resourceKey + (call.ok ? 'passed' : 'failed'))}
                      </span>{' '}
                      <code>{call.kind}</code> {call.args_summary}
                    </summary>
                    <pre className="sf-code-block">{call.output_preview}</pre>
                  </details>
                ))}
              </div>
            );
          })}
        </section>
      )}
    </>
  );
}

function IntentCompilerStage({
  selectedId,
  autoChain,
  onEnableAutoChain,
  onContinueToPlanner,
}: {
  selectedId?: string;
  autoChain: boolean;
  onEnableAutoChain: () => void;
  onContinueToPlanner: (intentId: string, contractYaml?: string | null, forceAutoStart?: boolean) => Promise<void>;
}) {
  const { i18n } = useTranslation();
  const t = useMemo(() => i18n.getFixedT('en'), [i18n]);
  const [env, setEnv] = useState<IntentEnvironment | null>(null);
  const [presets, setPresets] = useState<IntentPreset[]>(DEFAULT_OFFICIAL_PRESETS);
  const [mode, setMode] = useState<'preset' | 'custom' | 'guided'>('preset');
  const [targetsData, setTargetsData] = useState<Stage0TargetsResponse | null>(null);
  const [targetsError, setTargetsError] = useState('');
  const [pollWarning, setPollWarning] = useState('');
  const [pollRetryNonce, setPollRetryNonce] = useState(0);
  const [chosenPreset, setChosenPreset] = useState(DEFAULT_OFFICIAL_PRESETS[0].id);
  const [requestText, setRequestText] = useState(DEFAULT_OFFICIAL_PRESETS[0].text ?? '');
  const [requestSlug, setRequestSlug] = useState(DEFAULT_OFFICIAL_PRESETS[0].slug ?? DEFAULT_OFFICIAL_PRESETS[0].id);
  const [requestTarget, setRequestTarget] = useState(DEFAULT_OFFICIAL_PRESETS[0].target ?? 'spec/muse-spark-open-on-dgx-spark/target');
  const [requestRepo, setRequestRepo] = useState(
    DEFAULT_OFFICIAL_PRESETS[0].repo ?? 'https://github.com/ggml-org/llama.cpp',
  );
  const [requestRevision, setRequestRevision] = useState(
    DEFAULT_OFFICIAL_PRESETS[0].revision ?? '9048bad8d6e3a0f9f1726e238e451181c7e02613',
  );
  const [requestMinDeliveries, setRequestMinDeliveries] = useState(
    DEFAULT_OFFICIAL_PRESETS[0].min_deliveries != null ? String(DEFAULT_OFFICIAL_PRESETS[0].min_deliveries) : '',
  );
  const [requestMaxDeliveries, setRequestMaxDeliveries] = useState(
    DEFAULT_OFFICIAL_PRESETS[0].max_deliveries != null ? String(DEFAULT_OFFICIAL_PRESETS[0].max_deliveries) : '',
  );
  const [requestDimensionShape, setRequestDimensionShape] = useState(
    DEFAULT_OFFICIAL_PRESETS[0].dimension_shape ?? '',
  );
  const [docs, setDocs] = useState<Attachment[]>([]);
  const [datasets, setDatasets] = useState<Attachment[]>([]);
  const [codeDir, setCodeDir] = useState('');
  const [codeRole, setCodeRole] = useState<string>(codeRoles[0]);
  const [taskDir, setTaskDir] = useState('');
  const taskBundleDir = taskDir.trim();
  const [bundleOverrides, setBundleOverrides] = useState({
    slug: '', target: '', repo: '', revision: '', minDeliveries: '', maxDeliveries: '', dimensionShape: '',
  });
  const requestFields = taskBundleDir
    ? bundleOverrides
    : {
        slug: requestSlug,
        target: requestTarget,
        repo: requestRepo,
        revision: requestRevision,
        minDeliveries: requestMinDeliveries,
        maxDeliveries: requestMaxDeliveries,
        dimensionShape: requestDimensionShape,
      };
  function editField(key: keyof typeof requestFields, value: string) {
    if (taskBundleDir) {
      setBundleOverrides((previous) => ({ ...previous, [key]: value }));
    } else {
      const setters = {
        slug: setRequestSlug,
        target: setRequestTarget,
        repo: setRequestRepo,
        revision: setRequestRevision,
        minDeliveries: setRequestMinDeliveries,
        maxDeliveries: setRequestMaxDeliveries,
        dimensionShape: setRequestDimensionShape,
      };
      setters[key](value);
    }
  }
  const [runs, setRuns] = useState<IntentSummary[]>([]);
  const [busy, setBusy] = useState<string[]>([]);
  const [detail, setDetail] = useState<IntentDetail | null>(null);
  const [activeArtifactTab, setActiveArtifactTab] = useState<'sheet' | 'contract' | 'grounding'>('sheet');
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState('');
  const [autoAdvancedId, setAutoAdvancedId] = useState('');
  const sawFreshRunIdsRef = useRef<Set<string>>(new Set());

  const activeId = selectedId || runs[0]?.id || '';

  const refreshRuns = useCallback(async () => {
    try {
      const res = await intentApi.runs();
      setRuns(res.runs);
      setBusy(res.busy);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    }
  }, []);

  useEffect(() => {
    void intentApi
      .environment()
      .then(setEnv)
      .catch((err) => setError(String(err instanceof Error ? err.message : err)));
    void intentApi
      .presets()
      .then((res) => {
        if (res.presets.length > 0) {
          const merged = mergeOfficialPresets(res.presets);
          setPresets(merged);
          setChosenPreset((old) => old || merged[0].id);
        }
      })
      .catch(() => {});
    void stage0Api
      .listTargets()
      .then(setTargetsData)
      .catch((err) => setTargetsError(String(err instanceof Error ? err.message : err)));
    void refreshRuns();
  }, [refreshRuns]);

  const handleAutoFillPreset = useCallback((preset: IntentPreset, switchToCustom = false) => {
    setTaskDir('');
    setChosenPreset(preset.id);
    setRequestText(preset.text || preset.objective || '');
    setRequestSlug(preset.slug || preset.id);
    setRequestTarget(preset.target || 'spec/muse-spark-open-on-dgx-spark/target');
    setRequestRepo(preset.repo || 'https://github.com/ggml-org/llama.cpp');
    setRequestRevision(preset.revision || '9048bad8d6e3a0f9f1726e238e451181c7e02613');
    setRequestMinDeliveries(preset.min_deliveries != null ? String(preset.min_deliveries) : '');
    setRequestMaxDeliveries(preset.max_deliveries != null ? String(preset.max_deliveries) : '');
    setRequestDimensionShape(preset.dimension_shape ?? '');
    if (switchToCustom) {
      setMode('custom');
    }
  }, []);

  useEffect(() => {
    if (!activeId) {
      setDetail(null);
      setPollWarning('');
      return;
    }
    let stopped = false;
    let timer: number;
    let consecutiveErrors = 0;
    const poll = async () => {
      try {
        const next = await intentApi.detail(activeId);
        if (stopped) return;
        consecutiveErrors = 0;
        setPollWarning('');
        setDetail(next);
        if (LIVE_INTENT.has(next.status.state)) {
          sawFreshRunIdsRef.current.add(next.id);
          timer = window.setTimeout(poll, nextPollDelayMs(0));
        } else {
          void refreshRuns();
          if (
            autoChain &&
            sawFreshRunIdsRef.current.has(next.id) &&
            next.status.state === 'succeeded' &&
            next.planner_compatible &&
            autoAdvancedId !== next.id
          ) {
            setAutoAdvancedId(next.id);
            void onContinueToPlanner(next.id, next.contract_yaml, true);
          }
        }
      } catch (err) {
        if (stopped) return;
        const message = String(err instanceof Error ? err.message : err);
        if ((err as HttpError | null)?.status === 404) {
          setPollWarning('');
          setError(message);
          return;
        }
        consecutiveErrors += 1;
        const delay = nextPollDelayMs(consecutiveErrors);
        setPollWarning(t('softwareFactory.intent.pollTransientError', { error: message, seconds: (delay / 1000).toFixed(1) }));
        timer = window.setTimeout(poll, delay);
      }
    };
    void poll();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [activeId, autoChain, autoAdvancedId, onContinueToPlanner, pollRetryNonce, refreshRuns, t]);

  const handleStage0Compiled = useCallback(async (id: string) => {
    sawFreshRunIdsRef.current.add(id);
    await refreshRuns();
    window.location.hash = factoryHref('intent', id);
  }, [refreshRuns]);

  const launchIntentRun = async (enableE2E: boolean) => {
    if (enableE2E) {
      onEnableAutoChain();
    }
    setStarting(true);
    setError('');
    try {
      if (mode === 'custom') {
        const files = [...docs, ...datasets];
        if (files.some(({ file }) => file.size > MAX_UPLOAD_FILE_BYTES) ||
            files.reduce((total, { file }) => total + file.size, 0) > MAX_UPLOAD_TOTAL_BYTES) {
          throw new Error(t(resourceKey + 'sizeLimit'));
        }
      }
      const chosenPresetObj = presets.find((p) => p.id === chosenPreset);
      let res: { id: string };
      if (mode === 'preset') {
        if (chosenPresetObj?.source === 'prompt_preset') {
          res = await intentApi.startRequest({
            text: chosenPresetObj.text || chosenPresetObj.objective || '',
            slug: chosenPresetObj.slug || chosenPresetObj.id,
            ...(chosenPresetObj.target ? { target: chosenPresetObj.target } : {}),
            ...(chosenPresetObj.repo ? { repo: chosenPresetObj.repo } : {}),
            ...(chosenPresetObj.revision ? { revision: chosenPresetObj.revision } : {}),
            ...(chosenPresetObj.min_deliveries != null ? { min_deliveries: chosenPresetObj.min_deliveries } : {}),
            ...(chosenPresetObj.max_deliveries != null ? { max_deliveries: chosenPresetObj.max_deliveries } : {}),
            ...(chosenPresetObj.dimension_shape ? { dimension_shape: chosenPresetObj.dimension_shape } : {}),
          });
        } else {
          res = await intentApi.startPreset(chosenPreset);
        }
      } else {
        const parsedMin = parseOptionalDeliveryBound(requestFields.minDeliveries, 'min_deliveries');
        const parsedMax = parseOptionalDeliveryBound(requestFields.maxDeliveries, 'max_deliveries');
        if (parsedMin !== undefined && parsedMax !== undefined && parsedMin > parsedMax) {
          throw new Error(`min_deliveries (${parsedMin}) cannot exceed max_deliveries (${parsedMax})`);
        }
        const parsedShape = parseOptionalDimensionShape(requestFields.dimensionShape);
        res = await intentApi.startRequest({
          ...(taskBundleDir ? { task_dir: taskBundleDir } : { text: requestText }),
          ...(docs.length ? { docs: await Promise.all(docs.map(uploadFile)) } : {}),
          ...(datasets.length ? { datasets: await Promise.all(datasets.map(uploadFile)) } : {}),
          ...(codeDir.trim() ? { code_dir: { path: codeDir.trim(), role: codeRole } } : {}),
          ...(requestFields.slug.trim() ? { slug: requestFields.slug.trim() } : {}),
          ...(requestFields.target.trim() ? { target: requestFields.target.trim() } : {}),
          ...(requestFields.repo.trim() ? { repo: requestFields.repo.trim() } : {}),
          ...(requestFields.revision.trim() ? { revision: requestFields.revision.trim() } : {}),
          ...(parsedMin !== undefined ? { min_deliveries: parsedMin } : {}),
          ...(parsedMax !== undefined ? { max_deliveries: parsedMax } : {}),
          ...(parsedShape !== undefined ? { dimension_shape: parsedShape } : {}),
        });
      }
      sawFreshRunIdsRef.current.add(res.id);
      await refreshRuns();
      window.location.hash = factoryHref('intent', res.id);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setStarting(false);
    }
  };

  const handleDownloadYaml = () => {
    if (!detail?.contract_yaml) return;
    const blob = new Blob([detail.contract_yaml], { type: 'application/x-yaml;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const link = document.createElement('a');
    link.href = url;
    link.download = `${detail.status.contract_id || detail.id}.contract.yaml`;
    document.body.appendChild(link);
    link.click();
    link.remove();
    window.setTimeout(() => URL.revokeObjectURL(url), 1000);
  };

  const selectedPreset = presets.find((p) => p.id === chosenPreset);
  const canCompile =
    Boolean(env?.ready) &&
    !busy.length &&
    !starting &&
    (mode === 'preset' ? Boolean(chosenPreset) : Boolean(requestText.trim() || taskBundleDir));
  const isSchemaOnly = Boolean(
    detail &&
      (detail.status.verification === 'schema_only' ||
        (!detail.status.verification && detail.record?.source === 'shipped_contract')),
  );

  return (
    <div className="sf-stage-layout" data-testid="sf-intent-stage">
      <aside className="sf-rail" data-testid="sf-intent-rail">
        <div className="factory-heading">
          <div>
            <h1 style={{ fontSize: 18, margin: 0 }}>{t('softwareFactory.intent.title')}</h1>
            <p className="factory-muted" style={{ marginTop: 4, fontSize: 12.5 }}>
              {t('softwareFactory.intent.description')}
            </p>
          </div>
          <button
            type="button"
            className="factory-story-icon-button"
            onClick={() => void refreshRuns()}
            aria-label={t('factoryRuns.refresh')}
          >
            <RefreshCw size={15} aria-hidden />
          </button>
        </div>

        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          <span
            className={`planner-badge ${env?.ready ? 'is-good' : env === null ? '' : 'is-bad'}`}
            data-testid="sf-intent-env-badge"
          >
            <ShieldCheck size={12} style={{ marginRight: 4, verticalAlign: '-2px' }} aria-hidden />
            {env === null
              ? t('factoryRuns.loading')
              : env.ready
                ? t('softwareFactory.intent.ready')
                : t('softwareFactory.intent.missing')}
          </span>
          {env?.target && <span className="planner-badge">{env.target}</span>}
        </div>

        <div data-testid="sf-intent-autofill-section">
          <div style={{ fontSize: 12, fontWeight: 700, marginBottom: 6, color: '#334155' }}>
            {t('softwareFactory.intent.autoFillTitle')}
          </div>
          <div className="sf-autofill-grid" data-testid="sf-intent-autofill-grid">
            {presets.map((p) => {
              const active = chosenPreset === p.id;
              return (
                <button
                  key={p.id}
                  type="button"
                  className={`sf-autofill-chip ${active ? 'is-selected' : ''}`}
                  onClick={() => handleAutoFillPreset(p, mode === 'custom')}
                  data-testid={`sf-intent-autofill-${p.id}`}
                  title={p.text || p.objective || p.id}
                >
                  <code>{p.id}</code>
                  <small>
                    {p.source === 'compiler_example'
                      ? 'Ontology example'
                      : p.source === 'prompt_preset'
                        ? 'Live compile preset'
                        : 'Shipped contract'}
                  </small>
                </button>
              );
            })}
          </div>
        </div>

        <div className="sf-mode-tabs is-three" role="tablist">
          <button type="button" role="tab" aria-selected={mode === 'preset'} className={`sf-mode-tab ${mode === 'preset' ? 'is-active' : ''}`} onClick={() => setMode('preset')} data-testid="sf-intent-mode-preset">
            {t('softwareFactory.intent.modePreset')}
          </button>
          <button type="button" role="tab" aria-selected={mode === 'custom'} className={`sf-mode-tab ${mode === 'custom' ? 'is-active' : ''}`} onClick={() => setMode('custom')} data-testid="sf-intent-mode-custom">
            {t('softwareFactory.intent.modeCustom')}
          </button>
          <button type="button" role="tab" aria-selected={mode === 'guided'} className={`sf-mode-tab ${mode === 'guided' ? 'is-active' : ''}`} onClick={() => setMode('guided')} data-testid="sf-intent-mode-guided">
            {t('softwareFactory.intent.modeGuided')}
          </button>
        </div>

        {mode === 'preset' ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <label className="factory-planner-field">
              <span>{t('softwareFactory.intent.presetLabel')}</span>
              <select
                value={chosenPreset}
                onChange={(e) => {
                  const found = presets.find((x) => x.id === e.target.value);
                  if (found) handleAutoFillPreset(found, false);
                  else setChosenPreset(e.target.value);
                }}
                data-testid="sf-intent-preset-select"
              >
                {presets.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.id} {p.source === 'compiler_example' ? '(ontology example)' : ''}
                  </option>
                ))}
              </select>
            </label>
            {selectedPreset && (
              <div className="factory-planner-requirement" style={{ fontSize: 12.5 }}>
                {(selectedPreset.objective || selectedPreset.text) && (
                  <p style={{ margin: '0 0 6px' }}>{selectedPreset.objective || selectedPreset.text}</p>
                )}
                <div className="factory-muted" style={{ display: 'flex', flexDirection: 'column', gap: 2 }}>
                  <span>
                    ID: <code>{selectedPreset.id}</code>
                    {selectedPreset.target ? ` · Target: ${selectedPreset.target}` : ''}
                  </span>
                  {selectedPreset.repo && (
                    <span>
                      Repo: <code>{selectedPreset.repo}</code>
                    </span>
                  )}
                  {selectedPreset.revision && (
                    <span>
                      Commit: <code>{shortDigest(selectedPreset.revision, 12)}</code>
                    </span>
                  )}
                </div>
              </div>
            )}
          </div>
        ) : mode === 'guided' ? (
          <p className="factory-muted" style={{ margin: 0, fontSize: 12 }}>{t('softwareFactory.stage0.railHint')}</p>
        ) : (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
            <label className="factory-planner-field">
              <span>{t('softwareFactory.intent.requestLabel')}</span>
              <textarea
                className="planner-json-textarea"
                style={{ minHeight: 118 }}
                disabled={Boolean(taskBundleDir)}
                value={taskBundleDir ? '' : requestText}
                onChange={(e) => setRequestText(e.target.value)}
                placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : t('softwareFactory.intent.requestPlaceholder')}
                data-testid="sf-intent-request-textarea"
              />
            </label>
            <div className="sf-meta-grid">
              <label className="factory-planner-field">
                <span>{t('softwareFactory.intent.slugField')}</span>
                <input
                  type="text"
                  className="sf-meta-input"
                  value={requestFields.slug}
                  placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : undefined}
                  onChange={(e) => editField('slug', e.target.value)}
                  data-testid="sf-intent-slug-input"
                />
              </label>
              <label className="factory-planner-field">
                <span>{t('softwareFactory.intent.targetField')}</span>
                <input
                  type="text"
                  list="sf-intent-targets-list"
                  className="sf-meta-input"
                  value={requestFields.target}
                  title={requestFields.target}
                  placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : undefined}
                  onChange={(e) => editField('target', e.target.value)}
                  data-testid="sf-intent-target-input"
                />
                <datalist id="sf-intent-targets-list">
                  {(targetsData?.targets ?? []).map((tgt) => <option key={tgt.id} value={tgt.id} label={tgt.title} />)}
                </datalist>
              </label>
            </div>
            <label className="factory-planner-field">
              <span>{t('softwareFactory.intent.repoField')}</span>
              <input
                type="text"
                className="sf-meta-input"
                value={requestFields.repo}
                title={requestFields.repo}
                placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : undefined}
                onChange={(e) => editField('repo', e.target.value)}
                data-testid="sf-intent-repo-input"
              />
            </label>
            <label className="factory-planner-field">
              <span>{t('softwareFactory.intent.revisionField')}</span>
              <input
                type="text"
                className="sf-meta-input"
                value={requestFields.revision}
                title={requestFields.revision}
                placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : undefined}
                onChange={(e) => editField('revision', e.target.value)}
                data-testid="sf-intent-revision-input"
              />
            </label>
            <div className="sf-meta-grid">
              <label className="factory-planner-field">
                <span>Min Deliveries (1..4096)</span>
                <input
                  type="number"
                  min={1}
                  max={MAX_INTENT_DELIVERIES}
                  step={1}
                  className="sf-meta-input"
                  value={requestFields.minDeliveries}
                  placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : 'Optional (e.g. 1)'}
                  onChange={(e) => editField('minDeliveries', e.target.value)}
                  data-testid="sf-intent-min-deliveries-input"
                />
              </label>
              <label className="factory-planner-field">
                <span>Max Deliveries (1..4096)</span>
                <input
                  type="number"
                  min={1}
                  max={MAX_INTENT_DELIVERIES}
                  step={1}
                  className="sf-meta-input"
                  value={requestFields.maxDeliveries}
                  placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : 'Optional (1–4096, default auto)'}
                  onChange={(e) => editField('maxDeliveries', e.target.value)}
                  data-testid="sf-intent-max-deliveries-input"
                />
              </label>
            </div>
            <label className="factory-planner-field">
              <span>Dimension Shape (auto or C×D×R, optional)</span>
              <input
                type="text"
                className="sf-meta-input"
                value={requestFields.dimensionShape}
                placeholder={taskBundleDir ? t(resourceKey + 'fromBundle') : 'Optional (auto or e.g. 4x2x2)'}
                onChange={(e) => editField('dimensionShape', e.target.value)}
                data-testid="sf-intent-dimension-shape-input"
              />
            </label>
            <details className="sf-resource-panel" data-testid="factory-runs-intent-resource-panel">
              <summary data-testid="factory-runs-intent-resources-toggle">{t(resourceKey + 'optional')}</summary>
              <ResourcePicker group="docs" files={docs} onChange={setDocs} />
              <ResourcePicker group="datasets" files={datasets} onChange={setDatasets} />
              <label className="factory-planner-field">
                <span>{t(resourceKey + 'codeDir')}</span>
                <input value={codeDir} onChange={(e) => setCodeDir(e.target.value)} data-testid="factory-runs-intent-code-dir" />
              </label>
              {codeDir.trim() && (
                <label className="factory-planner-field">
                  <span>{t(resourceKey + 'role')}</span>
                  <select value={codeRole} onChange={(e) => setCodeRole(e.target.value)} data-testid="factory-runs-intent-code-role">
                    {codeRoles.map((role) => <option key={role}>{role}</option>)}
                  </select>
                </label>
              )}
              <label className="factory-planner-field">
                <span>{t(resourceKey + 'taskDir')}</span>
                <input value={taskDir} onChange={(e) => setTaskDir(e.target.value)} data-testid="factory-runs-intent-task-dir" />
              </label>
            </details>
          </div>
        )}

        {mode !== 'guided' && (
          <>
            <button type="button" className="sf-e2e-cta" disabled={!canCompile} onClick={() => void launchIntentRun(true)} data-testid="sf-intent-one-click-e2e-btn">
              <Zap size={14} aria-hidden />
              <span>{starting ? t('softwareFactory.intent.compiling') : t('softwareFactory.intent.oneClickE2EBtn')}</span>
            </button>
            <button type="button" className="factory-story-launch-button" disabled={!canCompile} onClick={() => void launchIntentRun(false)} data-testid="sf-intent-compile-btn">
              {starting ? t('softwareFactory.intent.compiling') : t('softwareFactory.intent.compileBtn')}
            </button>
          </>
        )}

        <h2 style={{ fontSize: 13, margin: '8px 0 0' }}>{t('softwareFactory.intent.history')}</h2>
        {runs.length === 0 && <p className="factory-muted">{t('softwareFactory.intent.empty')}</p>}
        <ul className="factory-planner-runs" data-testid="sf-intent-runs-list">
          {runs.map((r) => (
            <li key={r.id}>
              <a href={factoryHref('intent', r.id)} aria-current={r.id === activeId ? 'page' : undefined}>
                <strong>{r.contract_id ?? r.preset_id ?? r.id}</strong>
                <span className={`factory-planner-state is-${r.state}`}>{r.state}</span>
                <small>{r.created ? new Date(r.created * 1000).toLocaleString() : r.id}</small>
              </a>
            </li>
          ))}
        </ul>
      </aside>

      <section className="sf-main" data-testid="sf-intent-main">
        {error && (
          <div className="factory-error" role="alert">
            {error}
          </div>
        )}
        {pollWarning && (
          <div className="sf-stage0-notice sf-stage0-poll-warn" role="status">
            <span>{pollWarning}</span>
            <button type="button" className="planner-btn" onClick={() => setPollRetryNonce((n) => n + 1)} data-testid="sf-intent-poll-retry">
              {t('softwareFactory.intent.pollRetryNow')}
            </button>
          </div>
        )}
        {mode === 'guided' && (
          <Stage0IntakePanel
            targetsData={targetsData}
            targetsError={targetsError}
            envReady={Boolean(env?.ready)}
            compilerBusy={busy.length > 0}
            onCompiled={handleStage0Compiled}
          />
        )}

        {!detail ? (
          mode !== 'guided' && (
            <div className="sf-card">
              <h2 style={{ margin: '0 0 6px', fontSize: 16 }}>{t('softwareFactory.intent.title')}</h2>
              <p className="factory-muted" style={{ margin: 0 }}>{t('softwareFactory.intent.empty')}</p>
              {env?.doctor_output && <pre className="sf-code-block" style={{ marginTop: 12 }}>{env.doctor_output}</pre>}
            </div>
          )
        ) : (
          <>
            <div className="sf-card">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap' }}>
                <div>
                  <p className="factory-story-kicker" style={{ margin: 0 }}>{detail.id}</p>
                  <h2 style={{ margin: '2px 0 0', fontSize: 18 }}>
                    {detail.status.contract_id ?? detail.status.preset_id ?? detail.id}
                  </h2>
                </div>
                <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
                  <span className={`factory-planner-state is-${detail.status.state}`} data-testid="sf-intent-state">
                    {detail.status.state}
                    {detail.status.phase ? ` · ${detail.status.phase}` : ''}
                  </span>
                  {detail.status.state === 'succeeded' && !isSchemaOnly && (
                    <span className="planner-badge is-good" data-testid="sf-intent-zero-findings">
                      <CheckCircle2 size={12} style={{ marginRight: 4, verticalAlign: '-2px' }} aria-hidden />
                      {t('softwareFactory.intent.zeroFindings')}
                    </span>
                  )}
                  {detail.status.state === 'succeeded' && isSchemaOnly && (
                    <span className="planner-badge is-warn" data-testid="sf-intent-schema-only">
                      <AlertTriangle size={12} style={{ marginRight: 4, verticalAlign: '-2px' }} aria-hidden />
                      {t('softwareFactory.intent.schemaOnly')}
                    </span>
                  )}
                  {detail.status.state === 'succeeded' && detail.planner_compatible && (
                    <span className="planner-badge is-good" data-testid="sf-intent-planner-compatible">
                      {t('softwareFactory.intent.plannerReady')}
                    </span>
                  )}
                  {detail.status.state === 'succeeded' && !detail.planner_compatible && (
                    <span className="planner-badge is-bad" data-testid="sf-intent-planner-incompatible">
                      <AlertTriangle size={12} style={{ marginRight: 4, verticalAlign: '-2px' }} aria-hidden />
                      {t('softwareFactory.intent.plannerIncompatible')}
                    </span>
                  )}
                </div>
              </div>
              {detail.status.error && (
                <p className="factory-error" style={{ marginTop: 10, marginBottom: 0 }}>
                  {detail.status.error}
                </p>
              )}
              {detail.planner_problems.length > 0 && (
                <div className="factory-error" style={{ marginTop: 10 }}>
                  {detail.planner_problems.join('; ')}
                </div>
              )}
              {detail.stage0 && (
                <div className="sf-provenance-strip" style={{ marginTop: 10 }} data-testid="sf-intent-stage0-summary">
                  <span className="planner-badge is-info">{t('softwareFactory.intent.stage0Summary')}</span>
                  <code className="sf-stage0-anchor">{detail.stage0.session_id}</code>
                  <code className="sf-stage0-anchor">{detail.stage0.spec_id}</code>
                  {detail.stage0.mode && <code className="sf-stage0-anchor">mode={detail.stage0.mode}</code>}
                  {detail.stage0.freedom && <code className="sf-stage0-anchor">freedom={detail.stage0.freedom}</code>}
                  {detail.stage0.safety_bar && <code className="sf-stage0-anchor">safety_bar={detail.stage0.safety_bar}</code>}
                  {detail.stage0.overlay_conclusion && <span className="planner-badge">{detail.stage0.overlay_conclusion}</span>}
                </div>
              )}
            </div>

            <IntentResourceDetails detail={detail} />

            {detail.status.state === 'succeeded' && detail.planner_compatible && (
              <div className="sf-banner-good" data-testid="sf-intent-handoff-banner">
                <div>
                  <strong>
                    {isSchemaOnly
                      ? t('softwareFactory.intent.handoffSchemaOnlyTitle')
                      : t('softwareFactory.intent.handoffVerifiedTitle')}
                  </strong>
                  <p className="factory-muted" style={{ margin: '4px 0 0', fontSize: 12.5 }}>
                    {detail.contract_summary?.objective ?? (
                      isSchemaOnly
                        ? t('softwareFactory.intent.handoffSchemaOnlySubtitle')
                        : t('softwareFactory.intent.handoffVerifiedSubtitle')
                    )}
                  </p>
                </div>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="planner-btn is-primary"
                    onClick={() => void onContinueToPlanner(detail.id, detail.contract_yaml, true)}
                    data-testid="sf-intent-continue-planner"
                  >
                    {t('softwareFactory.intent.continueToPlanner')}
                  </button>
                  <button
                    type="button"
                    className="planner-btn"
                    onClick={handleDownloadYaml}
                    data-testid="sf-intent-download-yaml"
                  >
                    <Download size={14} aria-hidden />
                    {t('softwareFactory.intent.downloadYaml')}
                  </button>
                </div>
              </div>
            )}

            <div className="sf-card">
              <div className="planner-subnav-tabs" role="tablist" style={{ marginBottom: 12 }}>
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeArtifactTab === 'sheet'}
                  className="planner-subnav-tab"
                  onClick={() => setActiveArtifactTab('sheet')}
                  data-testid="sf-intent-tab-sheet"
                >
                  {t('softwareFactory.intent.tabs.sheet')}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeArtifactTab === 'contract'}
                  className="planner-subnav-tab"
                  onClick={() => setActiveArtifactTab('contract')}
                  data-testid="sf-intent-tab-contract"
                >
                  {t('softwareFactory.intent.tabs.contract')}
                </button>
                <button
                  type="button"
                  role="tab"
                  aria-selected={activeArtifactTab === 'grounding'}
                  className="planner-subnav-tab"
                  onClick={() => setActiveArtifactTab('grounding')}
                  data-testid="sf-intent-tab-grounding"
                >
                  {t('softwareFactory.intent.tabs.grounding')}
                </button>
              </div>

              {activeArtifactTab === 'sheet' && (
                <pre className="sf-ascii-sheet" data-testid="sf-intent-sheet-view">
                  {detail.sheet_txt || 'Human Review Sheet will appear once assembly & check_core complete.'}
                </pre>
              )}
              {activeArtifactTab === 'contract' && (
                <pre className="sf-code-block" data-testid="sf-intent-contract-view">
                  {detail.contract_yaml || 'contract.yaml not yet available.'}
                </pre>
              )}
              {activeArtifactTab === 'grounding' && (
                <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
                  {detail.check_txt && (
                    <div>
                      <h4 style={{ margin: '0 0 6px', fontSize: 12.5 }}>check_core.py (16 Independent Checks)</h4>
                      <pre className="sf-code-block">{detail.check_txt}</pre>
                    </div>
                  )}
                  {detail.ground_yaml && (
                    <div>
                      <h4 style={{ margin: '0 0 6px', fontSize: 12.5 }}>Ontology Grounding Slice (ground.yaml)</h4>
                      <pre className="sf-code-block">{detail.ground_yaml}</pre>
                    </div>
                  )}
                </div>
              )}
            </div>
          </>
        )}
      </section>
    </div>
  );
}

function SchedulerStage({
  selectedRunId,
  incomingPlanId,
  incomingIntentId,
  handoffNotice,
}: {
  selectedRunId?: string;
  incomingPlanId?: string;
  incomingIntentId?: string;
  handoffNotice?: string;
}) {
  const { i18n } = useTranslation();
  const t = useMemo(() => i18n.getFixedT('en'), [i18n]);
  const [schedEnv, setSchedEnv] = useState<SchedulerEnvironment | null>(null);
  const [verifiedPlans, setVerifiedPlans] = useState<PlanSummary[]>([]);
  const [chosenPlanId, setChosenPlanId] = useState(incomingPlanId ?? '');
  const [schedulerMode, setSchedulerMode] = useState<SchedulerMode>('live');
  const [customGraphText, setCustomGraphText] = useState('');
  const [runs, setRuns] = useState<ScheduledRunSummary[]>([]);
  const [detail, setDetail] = useState<ScheduledRunDetail | null>(null);
  const [selectedNodeId, setSelectedNodeId] = useState<string>('');
  const [liveBrief, setLiveBrief] = useState<JsonRecord | null>(null);
  const [lastFinalizeResult, setLastFinalizeResult] = useState<FinalizeNodeResponse | null>(null);
  const [capsules, setCapsules] = useState<CapsuleCard[]>([]);
  const [busyAction, setBusyAction] = useState(false);
  const [error, setError] = useState('');

  const activeRunId = selectedRunId || runs[0]?.run_id || '';
  const capsuleNameById = useMemo(
    () => new Map(capsules.map((c) => [c.id, c.name])),
    [capsules],
  );

  const refreshAll = useCallback(async () => {
    try {
      const [schedRes, planRes, envRes] = await Promise.all([
        schedulerApi.runs(),
        plannerApi.runs(),
        schedulerApi.environment().catch(() => null),
      ]);
      setRuns(schedRes.runs);
      if (envRes) setSchedEnv(envRes);
      const succeeded = planRes.runs.filter((r) => r.state === 'succeeded');
      setVerifiedPlans(succeeded);
      setChosenPlanId((old) => old || incomingPlanId || succeeded[0]?.id || '');
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    }
  }, [incomingPlanId]);

  useEffect(() => {
    if (incomingPlanId) setChosenPlanId(incomingPlanId);
  }, [incomingPlanId]);

  useEffect(() => {
    const controller = new AbortController();
    void refreshAll();
    void capsuleApi
      .catalog(controller.signal, false)
      .then((res) => setCapsules(res.capsules))
      .catch(() => {});
    return () => controller.abort();
  }, [refreshAll]);

  const loadDetail = useCallback(async (runId: string) => {
    if (!runId) {
      setDetail(null);
      return;
    }
    try {
      const next = await schedulerApi.detail(runId);
      setDetail(next);
      setSelectedNodeId((old) => {
        if (old && next.nodes.some((n) => n.node_id === old)) return old;
        const firstFinalized = next.nodes.find((n) => n.finalized)?.node_id;
        const firstToFinalize = next.next_work.to_finalize?.[0]
          ? frontierNodeId(next.next_work.to_finalize[0])
          : undefined;
        return firstFinalized || firstToFinalize || next.nodes[0]?.node_id || '';
      });
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    }
  }, []);

  const isControllerActive = Boolean(detail?.controller_running);
  useEffect(() => {
    if (!activeRunId) {
      setDetail(null);
      return;
    }
    void loadDetail(activeRunId);
    const intervalMs = isControllerActive ? 1200 : 3000;
    const timer = window.setInterval(() => {
      void loadDetail(activeRunId);
      if (isControllerActive) void refreshAll();
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [activeRunId, isControllerActive, loadDetail, refreshAll]);

  const handleInitFromPlan = async (autoStart = false) => {
    if (!chosenPlanId) return;
    setBusyAction(true);
    setError('');
    try {
      const res = await schedulerApi.initFromPlan(chosenPlanId, incomingIntentId, schedulerMode, schedulerMode === 'live');
      if (autoStart) {
        await schedulerApi.startController(res.run_id);
      }
      await refreshAll();
      window.location.hash = factoryHref('scheduler', res.run_id);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setBusyAction(false);
    }
  };

  const handleInitCustomGraph = async () => {
    setBusyAction(true);
    setError('');
    try {
      const parsed = JSON.parse(customGraphText) as JsonRecord;
      const res = await schedulerApi.initFromGraph(parsed, incomingIntentId);
      await refreshAll();
      window.location.hash = factoryHref('scheduler', res.run_id);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setBusyAction(false);
    }
  };

  const handleFinalize = async (nodeId?: string, previewOnly = false) => {
    if (!activeRunId) return;
    setBusyAction(true);
    setError('');
    try {
      const res = await schedulerApi.finalize(activeRunId, {
        ...(nodeId ? { node_id: nodeId } : {}),
        preview_only: previewOnly,
      });
      setLastFinalizeResult(res);
      setSelectedNodeId(res.node_id);
      setLiveBrief(res.brief);
      await Promise.all([loadDetail(activeRunId), refreshAll()]);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setBusyAction(false);
    }
  };

  const handleInspectBrief = async (nodeId: string) => {
    if (!activeRunId) return;
    setSelectedNodeId(nodeId);
    setError('');
    try {
      const brief = await schedulerApi.nodeBrief(activeRunId, nodeId);
      setLiveBrief(brief);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    }
  };

  const handleOperator = async (
    action: 'pause' | 'resume' | 'hold' | 'release' | 'reopen',
    nodeId?: string,
  ) => {
    if (!activeRunId) return;
    setBusyAction(true);
    setError('');
    try {
      await schedulerApi.operator(activeRunId, { action, node_id: nodeId });
      await Promise.all([loadDetail(activeRunId), refreshAll()]);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setBusyAction(false);
    }
  };

  const handleStartController = async () => {
    if (!activeRunId) return;
    setBusyAction(true);
    setError('');
    try {
      await schedulerApi.startController(activeRunId);
      await Promise.all([loadDetail(activeRunId), refreshAll()]);
    } catch (err) {
      setError(String(err instanceof Error ? err.message : err));
    } finally {
      setBusyAction(false);
    }
  };

  const graphModel = useMemo(() => (detail?.graph ? detectGraph(detail.graph) : null), [detail?.graph]);
  const selectedNode: ScheduledNodeView | undefined = useMemo(
    () => detail?.nodes.find((n) => n.node_id === selectedNodeId),
    [detail?.nodes, selectedNodeId],
  );
  const finalOutputs = detail?.final_outputs;

  return (
    <div className="sf-stage-layout" data-testid="sf-scheduler-stage">
      <aside className="sf-rail" data-testid="sf-scheduler-rail">
        <div className="factory-heading">
          <div>
            <h1 style={{ fontSize: 18, margin: 0 }}>{t('softwareFactory.scheduler.title')}</h1>
            <p className="factory-muted" style={{ marginTop: 4, fontSize: 12.5 }}>
              {t('softwareFactory.scheduler.description', {
                catalogLabel: capsules.length > 0 ? `${capsules.length}-CC` : 'CC',
              })}
            </p>
          </div>
          <button
            type="button"
            className="factory-story-icon-button"
            onClick={() => void refreshAll()}
            aria-label={t('factoryRuns.refresh')}
          >
            <RefreshCw size={15} aria-hidden />
          </button>
        </div>

        {schedEnv && (
          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }} data-testid="sf-scheduler-env-strip">
            <span className={`planner-badge ${schedEnv.git_available ? 'is-good' : 'is-bad'}`}>
              {schedEnv.git_available ? 'Git Ready' : 'Git Missing'}
            </span>
            <span className={`planner-badge ${schedEnv.scheduler_available ? 'is-good' : 'is-warn'}`}>
              {schedEnv.scheduler_available ? 'Scheduler Model API Ready' : 'Scheduler Model API Needs Configuration'}
            </span>
            {schedEnv.replanner_configured && (
              <span className="planner-badge is-good">Replanner Enabled</span>
            )}
          </div>
        )}

        <div className="planner-custom-editor" style={{ marginTop: 0 }}>
          <strong style={{ fontSize: 12.5 }}>{t('softwareFactory.scheduler.incomingTitle')}</strong>
          {verifiedPlans.length > 0 ? (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8, marginTop: 8 }}>
              <label className="factory-planner-field">
                <span>{t('softwareFactory.scheduler.selectPlan')}</span>
                <select
                  value={chosenPlanId}
                  onChange={(e) => setChosenPlanId(e.target.value)}
                  data-testid="sf-scheduler-plan-select"
                >
                  {verifiedPlans.map((p) => (
                    <option key={p.id} value={p.id}>
                      {p.requirements_id ?? p.id} ({p.nodes ?? '?'} nodes · {p.id.slice(-10)})
                    </option>
                  ))}
                </select>
              </label>
              <label className="factory-planner-field">
                <span>{t('softwareFactory.scheduler.modeLabel')}</span>
                <select
                  value={schedulerMode}
                  onChange={(e) => setSchedulerMode(e.target.value as SchedulerMode)}
                  data-testid="sf-scheduler-mode-select"
                >
                  <option value="live">{t('softwareFactory.scheduler.modeLive')}</option>
                  <option value="rehearse">{t('softwareFactory.scheduler.modeRehearse')}</option>
                </select>
              </label>
              <button
                type="button"
                className="planner-btn is-primary"
                disabled={!chosenPlanId || busyAction}
                onClick={() => void handleInitFromPlan(false)}
                data-testid="sf-scheduler-init-btn"
                style={{ justifyContent: 'center' }}
              >
                {busyAction ? t('softwareFactory.scheduler.initializing') : t('softwareFactory.scheduler.initBtn')}
              </button>
              {schedulerMode === 'live' && (
                <button
                  type="button"
                  className="sf-e2e-cta"
                  disabled={!chosenPlanId || busyAction}
                  onClick={() => void handleInitFromPlan(true)}
                  data-testid="sf-scheduler-init-and-start-btn"
                >
                  <Play size={13} aria-hidden />
                  <span>Init Live & Start Controller</span>
                </button>
              )}
            </div>
          ) : (
            <p className="factory-muted" style={{ margin: '6px 0 0', fontSize: 12 }}>
              {t('softwareFactory.scheduler.noVerifiedPlans')}
            </p>
          )}

          <details style={{ marginTop: 10 }}>
            <summary className="factory-muted" style={{ fontSize: 12, cursor: 'pointer' }}>
              {t('softwareFactory.scheduler.uploadGraph')}
            </summary>
            <textarea
              className="planner-json-textarea"
              style={{ minHeight: 90, marginTop: 6 }}
              value={customGraphText}
              onChange={(e) => setCustomGraphText(e.target.value)}
              placeholder='{"graph": {...}, "contract": {...}, "plan": {...}, "task": {...}}'
              data-testid="sf-scheduler-custom-graph"
            />
            <button
              type="button"
              className="planner-btn"
              disabled={!customGraphText.trim() || busyAction}
              onClick={() => void handleInitCustomGraph()}
              style={{ marginTop: 6, width: '100%', justifyContent: 'center' }}
              data-testid="sf-scheduler-init-custom-btn"
            >
              {t('softwareFactory.scheduler.initCustomBtn')}
            </button>
          </details>
        </div>

        <h2 style={{ fontSize: 13, margin: '6px 0 0' }}>{t('softwareFactory.scheduler.history')}</h2>
        {runs.length === 0 && <p className="factory-muted">{t('softwareFactory.scheduler.empty')}</p>}
        <ul className="factory-planner-runs" data-testid="sf-scheduler-runs-list">
          {runs.map((r) => (
            <li key={r.run_id}>
              <a
                href={factoryHref('scheduler', r.run_id)}
                aria-current={r.run_id === activeRunId ? 'page' : undefined}
              >
                <strong>{r.task_id}</strong>
                <span className={`factory-planner-state ${r.counts.delivered ? 'is-succeeded' : 'is-running'}`}>
                  {r.counts.delivered
                    ? 'delivered'
                    : r.paused
                      ? 'paused'
                      : `${r.mode} · ${r.finalized_count} finalized`}
                </span>
                <small>
                  {r.source_plan_id ? `Plan: ${r.source_plan_id.slice(-12)} · ` : ''}
                  Run: {r.run_id.slice(0, 10)}
                </small>
              </a>
            </li>
          ))}
        </ul>
      </aside>

      <section className="sf-main" data-testid="sf-scheduler-main">
        {(error || handoffNotice) && (
          <div className="factory-error" role="alert">
            {error || handoffNotice}
          </div>
        )}

        {!detail ? (
          <div className="sf-card">
            <h2 style={{ margin: '0 0 6px', fontSize: 16 }}>{t('softwareFactory.scheduler.title')}</h2>
            <p className="factory-muted" style={{ margin: 0 }}>
              {t('softwareFactory.scheduler.empty')}
            </p>
          </div>
        ) : (
          <>
            <div className="sf-card">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'flex-start', gap: 12, flexWrap: 'wrap' }}>
                <div>
                  <p className="factory-story-kicker" style={{ margin: 0 }}>
                    Run {detail.run_id} · mode: {detail.mode}
                  </p>
                  <h2 style={{ margin: '2px 0 6px', fontSize: 18 }} data-testid="sf-scheduler-task-title">
                    {detail.task_id}
                  </h2>
                  <div className="sf-provenance-strip" data-testid="sf-scheduler-provenance">
                    {detail.source_intent_id && (
                      <a href={factoryHref('intent', detail.source_intent_id)} className="planner-badge is-info">
                        Intent: {detail.source_intent_id}
                      </a>
                    )}
                    {detail.source_plan_id && (
                      <a href={factoryHref('planner', detail.source_plan_id)} className="planner-badge is-info">
                        Plan: {detail.source_plan_id}
                      </a>
                    )}
                    {detail.tlc_provenance.verification?.tlc?.passed && (
                      <span className="planner-badge is-good">
                        <ShieldCheck size={12} style={{ marginRight: 4, verticalAlign: '-2px' }} aria-hidden />
                        TLC Safety + Liveness Proven (Zero Downstream JVM)
                      </span>
                    )}
                    {detail.tlc_provenance.execution_model?.max_parallel && (
                      <span className="planner-badge">
                        max_parallel={detail.tlc_provenance.execution_model.max_parallel}
                      </span>
                    )}
                    {detail.checkout?.prepared && (
                      <span className="planner-badge is-good" title={detail.checkout.path}>
                        Checkout Pinned ({shortDigest(detail.checkout.commit, 10)})
                      </span>
                    )}
                  </div>
                </div>

                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="planner-btn is-primary"
                    disabled={busyAction || !detail.next_work.to_finalize?.length}
                    onClick={() => void handleFinalize(undefined, false)}
                    data-testid="sf-scheduler-finalize-next"
                  >
                    {busyAction ? t('softwareFactory.scheduler.finalizing') : t('softwareFactory.scheduler.finalizeNext')}
                  </button>
                  <button
                    type="button"
                    className="planner-btn"
                    disabled={busyAction || !detail.next_work.to_finalize?.length}
                    onClick={() => void handleFinalize(undefined, true)}
                    data-testid="sf-scheduler-preview-next"
                  >
                    {t('softwareFactory.scheduler.previewNext')}
                  </button>
                  <button
                    type="button"
                    className="planner-btn"
                    disabled={busyAction || detail.controller_running}
                    onClick={() => void handleStartController()}
                    data-testid="sf-scheduler-start-controller"
                  >
                    <Play size={13} aria-hidden />
                    {detail.controller_running ? 'Controller Active' : t('softwareFactory.scheduler.startController')}
                  </button>
                  {detail.paused ? (
                    <button
                      type="button"
                      className="planner-btn"
                      disabled={busyAction}
                      onClick={() => void handleOperator('resume')}
                      data-testid="sf-scheduler-resume-btn"
                    >
                      <Play size={13} aria-hidden />
                      {t('softwareFactory.scheduler.resume')}
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="planner-btn"
                      disabled={busyAction}
                      onClick={() => void handleOperator('pause')}
                      data-testid="sf-scheduler-pause-btn"
                    >
                      <Pause size={13} aria-hidden />
                      {t('softwareFactory.scheduler.pause')}
                    </button>
                  )}
                  <a
                    href={runHref(detail.run_id)}
                    className="planner-btn"
                    data-testid="sf-scheduler-open-inspector"
                  >
                    {t('softwareFactory.scheduler.openInspector')}
                  </a>
                </div>
              </div>
            </div>

            {finalOutputs && (
              <div className="sf-card" data-testid="sf-scheduler-final-outputs">
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap', marginBottom: 12 }}>
                  <h3 style={{ margin: 0, fontSize: 15 }}>
                    {t('softwareFactory.scheduler.finalDeliverables.title')}
                  </h3>
                  <span
                    className={`planner-badge ${
                      finalOutputs.terminal_decision.status === 'accepted'
                        ? 'is-good'
                        : finalOutputs.terminal_decision.status === 'rejected'
                          ? 'is-bad'
                          : finalOutputs.terminal_decision.status === 'running'
                            ? 'is-info'
                            : 'is-warn'
                    }`}
                    data-testid="sf-final-terminal-status"
                  >
                    Outcome: {finalOutputs.terminal_decision.status.toUpperCase()}
                    {finalOutputs.terminal_decision.decision_rev
                      ? ` (rev ${finalOutputs.terminal_decision.decision_rev})`
                      : ''}
                  </span>
                </div>

                {(finalOutputs.terminal_decision.summary || finalOutputs.terminal_decision.stop_reason) && (
                  <p className="factory-muted" style={{ margin: '0 0 12px', fontSize: 12.5 }}>
                    {finalOutputs.terminal_decision.summary || finalOutputs.terminal_decision.stop_reason}
                  </p>
                )}

                <div className="sf-deliverables-grid">
                  {/* 1. Sealed Release (`factory.release/1`) */}
                  <div className="sf-deliverable-box" data-testid="sf-final-release">
                    <h4>
                      <span>{t('softwareFactory.scheduler.finalDeliverables.releaseTitle')}</span>
                      <span className={`planner-badge ${finalOutputs.release ? 'is-good' : ''}`}>
                        {finalOutputs.release ? 'sealed' : 'awaiting delivery'}
                      </span>
                    </h4>
                    {finalOutputs.release ? (
                      <>
                        <dl className="sf-kv-list">
                          <dt>release_digest</dt>
                          <dd><code title={finalOutputs.release.release_digest}>{shortDigest(finalOutputs.release.release_digest, 20)}</code></dd>
                          {finalOutputs.release.source_bundle?.sha256 && (
                            <>
                              <dt>source_bundle</dt>
                              <dd>
                                <code title={finalOutputs.release.source_bundle.sha256}>
                                  {shortDigest(finalOutputs.release.source_bundle.sha256, 16)}
                                </code>
                                {finalOutputs.release.source_bundle.base_commit
                                  ? ` @ ${shortDigest(finalOutputs.release.source_bundle.base_commit, 10)}`
                                  : ''}
                              </dd>
                            </>
                          )}
                          {finalOutputs.release.image && (
                            <>
                              <dt>OCI image</dt>
                              <dd>
                                <code title={finalOutputs.release.image.manifest_digest ?? ''}>
                                  {shortDigest(
                                    finalOutputs.release.image.manifest_digest ??
                                      finalOutputs.release.image.config_digest,
                                    18,
                                  )}
                                </code>
                                {finalOutputs.release.image.profile
                                  ? ` · ${finalOutputs.release.image.profile}`
                                  : ''}
                              </dd>
                            </>
                          )}
                          {finalOutputs.release.pack?.sha256 && (
                            <>
                              <dt>weight_pack</dt>
                              <dd>
                                <code>{shortDigest(finalOutputs.release.pack.sha256, 16)}</code>
                                {typeof finalOutputs.release.pack.members === 'number'
                                  ? ` (${finalOutputs.release.pack.members} files)`
                                  : ''}
                              </dd>
                            </>
                          )}
                        </dl>
                        {finalOutputs.release.launch && Object.keys(finalOutputs.release.launch.arms).length > 0 && (
                          <details style={{ marginTop: 4 }}>
                            <summary style={{ fontSize: 11.5, fontWeight: 600, cursor: 'pointer' }}>
                              Per-Arm Launch Config ({Object.keys(finalOutputs.release.launch.arms).join(', ')})
                            </summary>
                            <pre className="sf-code-block" style={{ marginTop: 6, maxHeight: 190 }}>
                              {JSON.stringify(finalOutputs.release.launch.arms, null, 2)}
                            </pre>
                          </details>
                        )}
                      </>
                    ) : (
                      <small className="factory-muted">
                        Sealed factory.release/1 artifact will appear once the delivery node packages the candidate build.
                      </small>
                    )}
                  </div>

                  {/* 2. Lab Measurement & Terminal Decision (`factory.lab-report/1`) */}
                  <div className="sf-deliverable-box" data-testid="sf-final-lab-report">
                    <h4>
                      <span>{t('softwareFactory.scheduler.finalDeliverables.labTitle')}</span>
                      {finalOutputs.lab_report ? (
                        <span
                          className={`planner-badge ${
                            finalOutputs.lab_report.verdict === 'pass'
                              ? 'is-good'
                              : finalOutputs.lab_report.verdict === 'fail'
                                ? 'is-bad'
                                : 'is-warn'
                          }`}
                        >
                          {finalOutputs.lab_report.verdict ?? finalOutputs.lab_report.outcome}
                        </span>
                      ) : (
                        <span className="planner-badge">awaiting lab</span>
                      )}
                    </h4>
                    {finalOutputs.lab_report ? (
                      <>
                        {finalOutputs.lab_report.summary && (
                          <small className="factory-muted">{finalOutputs.lab_report.summary}</small>
                        )}
                        {finalOutputs.lab_report.arms.length > 0 && finalOutputs.lab_report.metrics.length > 0 && (
                          <div style={{ overflowX: 'auto' }}>
                            <table className="sf-diff-table" data-testid="sf-final-lab-metrics-table">
                              <thead>
                                <tr>
                                  <th>Arm</th>
                                  {finalOutputs.lab_report.metrics.map((m) => (
                                    <th key={m}><code>{m}</code></th>
                                  ))}
                                </tr>
                              </thead>
                              <tbody>
                                {finalOutputs.lab_report.arms.map((arm) => (
                                  <tr key={arm}>
                                    <td><code>{arm}</code></td>
                                    {finalOutputs.lab_report!.metrics.map((m) => {
                                      const cell = finalOutputs.lab_report!.per_arm_metrics[arm]?.[m];
                                      return (
                                        <td key={`${arm}-${m}`}>
                                          {cell && cell.value !== null && cell.value !== undefined
                                            ? `${cell.value}${cell.unit ? ` ${cell.unit}` : ''}`
                                            : '—'}
                                        </td>
                                      );
                                    })}
                                  </tr>
                                ))}
                              </tbody>
                            </table>
                          </div>
                        )}
                        {finalOutputs.lab_report.checks.length > 0 && (
                          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 4 }}>
                            {finalOutputs.lab_report.checks.map((chk, idx) => (
                              <span
                                key={`${chk.test_id}-${chk.check}-${idx}`}
                                className={`planner-badge ${
                                  chk.verdict === 'pass' ? 'is-good' : chk.verdict === 'fail' ? 'is-bad' : 'is-warn'
                                }`}
                              >
                                {chk.check ?? chk.test_id}
                                {chk.arm ? ` (${chk.arm})` : ''}: {chk.verdict}
                              </span>
                            ))}
                          </div>
                        )}
                      </>
                    ) : (
                      <small className="factory-muted">
                        Per-arm benchmark metrics (c-ttft, c-decode, c-peak, c-mem, c-quality) and parity/activation checks populate upon lab report ingestion.
                      </small>
                    )}
                  </div>

                  {/* 3. Audit Ledger & Causal Footage Links */}
                  <div className="sf-deliverable-box" data-testid="sf-final-audit-links">
                    <h4>
                      <span>{t('softwareFactory.scheduler.finalDeliverables.auditTitle')}</span>
                      {finalOutputs.run_record.available && (
                        <span className="planner-badge is-good">{finalOutputs.run_record.schema}</span>
                      )}
                    </h4>
                    {finalOutputs.run_record.available && (
                      <dl className="sf-kv-list">
                        <dt>contract</dt>
                        <dd><code>{shortDigest(finalOutputs.run_record.contract_sha256, 16)}</code></dd>
                        <dt>recorded</dt>
                        <dd>
                          {finalOutputs.run_record.nodes_count ?? 0} nodes · {finalOutputs.run_record.checks_count ?? 0} checks
                        </dd>
                      </dl>
                    )}
                    <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 4 }}>
                      {finalOutputs.audit_links.graph_json_url && (
                        <a
                          href={apiAssetHref(finalOutputs.audit_links.graph_json_url)}
                          className="planner-btn"
                          style={{ padding: '4px 9px', fontSize: 11.5 }}
                          data-testid="sf-audit-link-graph-json"
                        >
                          <Download size={12} aria-hidden />
                          graph.json
                        </a>
                      )}
                      {finalOutputs.audit_links.intent_footage_url && (
                        <a
                          href={apiAssetHref(finalOutputs.audit_links.intent_footage_url)}
                          className="planner-btn"
                          style={{ padding: '4px 9px', fontSize: 11.5 }}
                          data-testid="sf-audit-link-intent-footage"
                        >
                          <Download size={12} aria-hidden />
                          Stage 1 footage.jsonl
                        </a>
                      )}
                      {finalOutputs.audit_links.planner_footage_url && (
                        <a
                          href={apiAssetHref(finalOutputs.audit_links.planner_footage_url)}
                          className="planner-btn"
                          style={{ padding: '4px 9px', fontSize: 11.5 }}
                          data-testid="sf-audit-link-planner-footage"
                        >
                          <Download size={12} aria-hidden />
                          Stage 1-2 footage.jsonl
                        </a>
                      )}
                      <a
                        href={schedulerApi.runRecordUrl(detail.run_id)}
                        className="planner-btn is-primary"
                        style={{ padding: '4px 9px', fontSize: 11.5 }}
                        data-testid="sf-audit-link-run-record"
                      >
                        <Download size={12} aria-hidden />
                        factory.run-record/2
                      </a>
                    </div>
                  </div>
                </div>
              </div>
            )}

            <div className="sf-card" data-testid="sf-scheduler-frontier">
              <h3 style={{ margin: '0 0 12px', fontSize: 14 }}>{t('softwareFactory.scheduler.frontier.title')}</h3>
              <div className="sf-frontier-grid">
                <div className="sf-frontier-col">
                  <h4>
                    <span>{t('softwareFactory.scheduler.frontier.toFinalize')}</span>
                    <span className="planner-badge is-info">{detail.next_work.to_finalize?.length ?? 0}</span>
                  </h4>
                  {(detail.next_work.to_finalize ?? []).map((entry) => {
                    const nid = frontierNodeId(entry);
                    const obj = typeof entry === 'object' ? entry.objective : undefined;
                    return (
                      <div
                        key={nid}
                        className={`sf-node-chip ${selectedNodeId === nid ? 'is-selected' : ''}`}
                        onClick={() => setSelectedNodeId(nid)}
                      >
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <code>{nid}</code>
                          <span className="planner-badge">preliminary</span>
                        </div>
                        {obj && <small className="factory-muted">{obj}</small>}
                        <div className="planner-btn-row" style={{ marginTop: 2 }}>
                          <button
                            type="button"
                            className="planner-btn is-primary"
                            style={{ padding: '3px 8px', fontSize: 11 }}
                            disabled={busyAction}
                            onClick={(e) => {
                              e.stopPropagation();
                              void handleFinalize(nid, false);
                            }}
                            data-testid={`sf-finalize-node-${nid}`}
                          >
                            {t('softwareFactory.scheduler.nodeActions.finalize')}
                          </button>
                          <button
                            type="button"
                            className="planner-btn"
                            style={{ padding: '3px 8px', fontSize: 11 }}
                            onClick={(e) => {
                              e.stopPropagation();
                              void handleInspectBrief(nid);
                            }}
                          >
                            {t('softwareFactory.scheduler.nodeActions.brief')}
                          </button>
                          <button
                            type="button"
                            className="planner-btn"
                            style={{ padding: '3px 8px', fontSize: 11 }}
                            disabled={busyAction}
                            onClick={(e) => {
                              e.stopPropagation();
                              void handleOperator('hold', nid);
                            }}
                          >
                            {t('softwareFactory.scheduler.nodeActions.hold')}
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>

                <div className="sf-frontier-col">
                  <h4>
                    <span>{t('softwareFactory.scheduler.frontier.runnable')}</span>
                    <span className="planner-badge is-good">{detail.next_work.runnable?.length ?? 0}</span>
                  </h4>
                  {(detail.next_work.runnable ?? []).map((entry) => {
                    const nid = frontierNodeId(entry);
                    const obj = typeof entry === 'object' ? entry.objective : undefined;
                    return (
                      <div
                        key={nid}
                        className={`sf-node-chip ${selectedNodeId === nid ? 'is-selected' : ''}`}
                        onClick={() => setSelectedNodeId(nid)}
                        data-testid={`sf-runnable-node-${nid}`}
                      >
                        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <code>{nid}</code>
                          <span className="planner-badge is-good">finalized</span>
                        </div>
                        {obj && <small className="factory-muted">{obj}</small>}
                        <div className="planner-btn-row" style={{ marginTop: 2 }}>
                          <button
                            type="button"
                            className="planner-btn"
                            style={{ padding: '3px 8px', fontSize: 11 }}
                            disabled={busyAction}
                            onClick={(e) => {
                              e.stopPropagation();
                              void handleOperator('hold', nid);
                            }}
                          >
                            {t('softwareFactory.scheduler.nodeActions.hold')}
                          </button>
                        </div>
                      </div>
                    );
                  })}
                </div>

                <div className="sf-frontier-col">
                  <h4>
                    <span>{t('softwareFactory.scheduler.frontier.waiting')}</span>
                    <span className="planner-badge">{Object.keys(detail.next_work.waiting ?? {}).length}</span>
                  </h4>
                  {Object.entries(detail.next_work.waiting ?? {}).map(([nid, reason]) => (
                    <div
                      key={nid}
                      className={`sf-node-chip ${selectedNodeId === nid ? 'is-selected' : ''}`}
                      onClick={() => setSelectedNodeId(nid)}
                    >
                      <code>{nid}</code>
                      <small className="factory-muted">
                        {Array.isArray(reason) ? reason.join(', ') : String(reason)}
                      </small>
                    </div>
                  ))}
                </div>

                <div className="sf-frontier-col">
                  {(() => {
                    const heldIds = Array.from(
                      new Set([
                        ...(detail.next_work.held ?? []),
                        ...detail.nodes.filter((n) => Boolean(n.hold)).map((n) => n.node_id),
                      ]),
                    );
                    return (
                      <>
                        <h4>
                          <span>
                            {t('softwareFactory.scheduler.frontier.done')} / {t('softwareFactory.scheduler.frontier.held')}
                          </span>
                          <span className="planner-badge">
                            {(detail.next_work.done?.length ?? 0) + heldIds.length}
                          </span>
                        </h4>
                        {heldIds.map((nid) => (
                          <div key={`held-${nid}`} className="sf-node-chip" onClick={() => setSelectedNodeId(nid)}>
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                              <code>{nid}</code>
                              <span className="planner-badge is-warn">held</span>
                            </div>
                            <button
                              type="button"
                              className="planner-btn"
                              style={{ padding: '3px 8px', fontSize: 11 }}
                              disabled={busyAction}
                              onClick={(e) => {
                                e.stopPropagation();
                                void handleOperator('release', nid);
                              }}
                              data-testid={`sf-release-node-${nid}`}
                            >
                              {t('softwareFactory.scheduler.nodeActions.release')}
                            </button>
                          </div>
                        ))}
                        {(detail.next_work.done ?? []).map((nid) => (
                          <div key={`done-${nid}`} className="sf-node-chip" onClick={() => setSelectedNodeId(nid)}>
                            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                              <code>{nid}</code>
                              <span className="planner-badge is-good">done</span>
                            </div>
                          </div>
                        ))}
                      </>
                    );
                  })()}
                </div>
              </div>
            </div>

            {selectedNode && (
              <div className="sf-card" data-testid="sf-scheduler-node-inspector">
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 12, flexWrap: 'wrap', marginBottom: 12 }}>
                  <div>
                    <h3 style={{ margin: 0, fontSize: 15 }}>
                      {t('softwareFactory.scheduler.diffTitle')} · <code>{selectedNode.node_id}</code>
                    </h3>
                    {selectedNode.rationale && (
                      <p className="factory-muted" style={{ margin: '4px 0 0', fontSize: 12.5 }}>
                        {selectedNode.rationale}
                      </p>
                    )}
                  </div>
                  <span className={`planner-badge ${selectedNode.finalized ? 'is-good' : 'is-info'}`}>
                    {selectedNode.finalized ? 'stage: final (admitted)' : 'stage: preliminary'}
                  </span>
                </div>

                {selectedNode.bound_ccs.length > 0 && (
                  <div style={{ marginBottom: 14 }}>
                    <strong style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                      {t('softwareFactory.scheduler.boundCcs')}
                    </strong>
                    <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                      {selectedNode.bound_ccs.map((ccId) => {
                        const cname = capsuleNameById.get(ccId);
                        const ver = selectedNode.cc_versions[ccId];
                        return cname ? (
                          <a key={ccId} href={capsuleHref(cname)} className="planner-badge is-good">
                            {ccId}
                            {ver ? `@${ver}` : ''} <ExternalLink size={11} aria-hidden />
                          </a>
                        ) : (
                          <span key={ccId} className="planner-badge is-good">
                            {ccId}
                            {ver ? `@${ver}` : ''}
                          </span>
                        );
                      })}
                    </div>
                  </div>
                )}

                {selectedNode.diff && selectedNode.diff.length > 0 && (
                  <div style={{ marginBottom: 14 }}>
                    <strong style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                      {t('softwareFactory.scheduler.fieldDiff')}
                    </strong>
                    <table className="sf-diff-table" data-testid="sf-scheduler-diff-table">
                      <thead>
                        <tr>
                          <th>Path</th>
                          <th>Preliminary (Before)</th>
                          <th>Admitted Final (After)</th>
                        </tr>
                      </thead>
                      <tbody>
                        {selectedNode.diff.map((entry, idx) => (
                          <tr key={`${entry.path}-${idx}`}>
                            <td><code>{entry.path}</code></td>
                            <td><code>{JSON.stringify(entry.before)}</code></td>
                            <td><code>{JSON.stringify(entry.after)}</code></td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                )}

                {lastFinalizeResult && lastFinalizeResult.node_id === selectedNode.node_id && lastFinalizeResult.preview_only && (
                  <div style={{ marginBottom: 14 }}>
                    <strong style={{ fontSize: 12, display: 'block', marginBottom: 6 }}>
                      Preview Proposal (Uncommitted)
                    </strong>
                    <div className={lastFinalizeResult.validated ? 'factory-muted' : 'factory-error'} style={{ fontSize: 12, marginBottom: 6 }}>
                      {lastFinalizeResult.validated
                        ? 'Host draft (the planner contract with its eligible capsules bound) passes admission; nothing is admitted: the scheduler agent writes the final'
                        : `Host draft would be refused: ${(lastFinalizeResult.problems ?? []).join('; ')}`}
                    </div>
                    <pre className="sf-code-block">{JSON.stringify(lastFinalizeResult.proposal, null, 2)}</pre>
                  </div>
                )}

                {selectedNode.refusals.length > 0 && (
                  <div className="factory-error" style={{ marginBottom: 12 }}>
                    <strong>Refusals ({selectedNode.refusals.length}):</strong>
                    <ul style={{ margin: '4px 0 0', paddingLeft: 18 }}>
                      {selectedNode.refusals.map((ref) => (
                        <li key={ref.id}>
                          {ref.problems.join('; ')}
                        </li>
                      ))}
                    </ul>
                  </div>
                )}

                {liveBrief && (
                  <details open>
                    <summary style={{ fontSize: 12.5, fontWeight: 600, cursor: 'pointer', marginBottom: 6 }}>
                      {t('softwareFactory.scheduler.briefTitle')}
                    </summary>
                    <pre className="sf-code-block">{JSON.stringify(liveBrief, null, 2)}</pre>
                  </details>
                )}
              </div>
            )}

            {graphModel && (
              <div className="sf-card">
                <h3 style={{ margin: '0 0 10px', fontSize: 14 }}>Scheduled TaskGraph DAG</h3>
                <div className="factory-planner-graph">
                  <GraphViewer graph={graphModel} />
                </div>
              </div>
            )}
          </>
        )}
      </section>
    </div>
  );
}
