import { useCallback, useEffect, useMemo, useState } from 'react';
import {
  CheckCircle2,
  Download,
  ExternalLink,
  Layers,
  Pause,
  Play,
  RefreshCw,
  ShieldCheck,
  Sparkles,
} from 'lucide-react';
import { useTranslation } from 'react-i18next';
import type { JsonRecord } from './api';
import { FactoryRunsPage } from './FactoryRunsPage';
import { CapsulesPage } from './cc/CapsulesPage';
import { capsuleApi, type CapsuleCard } from './cc/capsuleApi';
import {
  capsuleHref,
  factoryHref,
  plannerHref,
  runHref,
  type FactoryEntry,
  type FactoryStage,
} from './softwareFactoryNav';
import { AblationTab } from './planner/AblationTab';
import { PlannerPage } from './planner/PlannerPage';
import { plannerApi, type PlanDetail, type PlanSummary } from './planner/plannerApi';
import {
  frontierNodeId,
  intentApi,
  schedulerApi,
  type FinalizeNodeResponse,
  type IntentDetail,
  type IntentEnvironment,
  type IntentPreset,
  type IntentSummary,
  type ScheduledNodeView,
  type ScheduledRunDetail,
  type ScheduledRunSummary,
} from './softwareFactoryApi';
import { GraphViewer } from './views/GraphViewer';
import { detectGraph } from './views/graphModel';
import './factoryRuns.css';
import './planner/planner.css';
import './softwareFactory.css';

const LIVE_INTENT = new Set(['pending', 'running']);

export function SoftwareFactoryPage({ entry }: { entry?: FactoryEntry }) {
  const { i18n } = useTranslation();
  const t = useMemo(() => i18n.getFixedT('en'), [i18n]);
  const [autoChain, setAutoChain] = useState(false);
  const [capsulesCount, setCapsulesCount] = useState<number | null>(null);
  const catalogLabel = capsulesCount ? `${capsulesCount}-CC` : 'CC';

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
  const [handoffPlanSucceeded, setHandoffPlanSucceeded] = useState(false);

  useEffect(() => {
    const controller = new AbortController();
    void capsuleApi
      .catalog(controller.signal, false)
      .then((res) => {
        if (res.capsules.length > 0) setCapsulesCount(res.capsules.length);
      })
      .catch(() => {});
    return () => controller.abort();
  }, []);

  useEffect(() => {
    if (entry?.view === 'softwareFactory') {
      if (entry.intentId) setHandoffIntentId(entry.intentId);
      if (entry.planId) setHandoffPlanId(entry.planId);
    }
  }, [entry]);

  // Determine active surface: pipeline stage vs utility view
  const activeUtility: 'pipeline' | 'capsules' | 'ablation' | 'inspector' = useMemo(() => {
    if (entry?.view === 'capabilityCapsules') return 'capsules';
    if (entry?.view === 'factoryRuns') return 'inspector';
    if (entry?.view === 'softwareFactory' && entry.tab === 'ablation') return 'ablation';
    return 'pipeline';
  }, [entry]);

  const activeStage: FactoryStage = useMemo(() => {
    if (entry?.view === 'softwareFactory') return entry.stage;
    return 'intent';
  }, [entry]);

  const goStage = useCallback((stage: FactoryStage, id?: string) => {
    window.location.hash = factoryHref(stage, id);
  }, []);

  const handleIntentContinue = useCallback(
    async (intentId: string, contractYaml?: string | null) => {
      setHandoffIntentId(intentId);
      if (contractYaml) setHandoffContractYaml(contractYaml);
      if (autoChain) {
        try {
          const { id } = await plannerApi.startFromIntent(intentId);
          setHandoffPlanId(id);
          window.location.hash = factoryHref('planner', id);
          return;
        } catch {
          // Fall back to opening Stage 2 pre-populated with the upstream intent
        }
      }
      window.location.hash = `${factoryHref('planner')}?intent=${encodeURIComponent(intentId)}`;
    },
    [autoChain],
  );

  const handleSendToScheduler = useCallback(
    async (planId: string, detail?: PlanDetail) => {
      setHandoffPlanId(planId);
      const sourceIntent = detail?.status.intent_run_id ?? handoffIntentId;
      try {
        const res = await schedulerApi.initFromPlan(planId, sourceIntent);
        window.location.hash = factoryHref('scheduler', res.run_id);
      } catch {
        window.location.hash = `${factoryHref('scheduler')}?plan=${encodeURIComponent(planId)}`;
      }
    },
    [handoffIntentId],
  );

  const handlePlanSucceeded = useCallback(
    (planId: string, detail: PlanDetail) => {
      setHandoffPlanId(planId);
      setHandoffPlanSucceeded(true);
      if (autoChain) {
        void handleSendToScheduler(planId, detail);
      }
    },
    [autoChain, handleSendToScheduler],
  );

  return (
    <div className="sf-studio" data-testid="software-factory-page" data-appearance="light">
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
          <label className="sf-autochain-toggle" title="Automatically launch Stage 2 and Stage 3 as upstream artifacts verify">
            <input
              type="checkbox"
              checked={autoChain}
              onChange={(e) => setAutoChain(e.target.checked)}
              data-testid="sf-autochain-checkbox"
            />
            <Sparkles size={13} aria-hidden />
            <span>{t('softwareFactory.autoChain')}</span>
          </label>

          <a
            href={capsuleHref()}
            className={`sf-util-btn ${activeUtility === 'capsules' ? 'is-active' : ''}`}
            data-testid="sf-util-capsules"
          >
            {t('softwareFactory.views.capsules')}{capsulesCount !== null ? ` (${capsulesCount})` : ''}
          </a>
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
        {activeUtility === 'capsules' && (
          <CapsulesPage name={entry?.view === 'capabilityCapsules' ? entry.capsule : undefined} />
        )}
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
            onContinueToPlanner={handleIntentContinue}
          />
        )}
        {activeUtility === 'pipeline' && activeStage === 'planner' && (
          <PlannerPage
            embedded
            plan={entry?.view === 'softwareFactory' ? entry.planId : handoffPlanId}
            upstreamIntentId={entry?.view === 'softwareFactory' ? (entry.intentId ?? handoffIntentId) : handoffIntentId}
            upstreamContractYaml={handoffContractYaml}
            onPlanStarted={(id) => {
              setHandoffPlanId(id);
              setHandoffPlanSucceeded(false);
            }}
            onPlanSucceeded={handlePlanSucceeded}
            onSendToScheduler={(id, detail) => void handleSendToScheduler(id, detail)}
          />
        )}
        {activeUtility === 'pipeline' && activeStage === 'scheduler' && (
          <SchedulerStage
            selectedRunId={entry?.view === 'softwareFactory' ? entry.runId : undefined}
            incomingPlanId={entry?.view === 'softwareFactory' ? (entry.planId ?? handoffPlanId) : handoffPlanId}
            incomingIntentId={handoffIntentId}
          />
        )}
      </div>
    </div>
  );
}

function IntentCompilerStage({
  selectedId,
  autoChain,
  onContinueToPlanner,
}: {
  selectedId?: string;
  autoChain: boolean;
  onContinueToPlanner: (intentId: string, contractYaml?: string | null) => Promise<void>;
}) {
  const { i18n } = useTranslation();
  const t = useMemo(() => i18n.getFixedT('en'), [i18n]);
  const [env, setEnv] = useState<IntentEnvironment | null>(null);
  const [presets, setPresets] = useState<IntentPreset[]>([]);
  const [mode, setMode] = useState<'preset' | 'custom'>('preset');
  const [chosenPreset, setChosenPreset] = useState('');
  const [requestText, setRequestText] = useState(
    'Reduce Muse Spark Open TTFT on DGX Spark by preloading top offline-ranked NVFP4 experts into a bounded resident cache in llama.cpp before token generation, with byte-identical fallback when disabled.',
  );
  const [runs, setRuns] = useState<IntentSummary[]>([]);
  const [busy, setBusy] = useState<string[]>([]);
  const [detail, setDetail] = useState<IntentDetail | null>(null);
  const [activeArtifactTab, setActiveArtifactTab] = useState<'sheet' | 'contract' | 'grounding'>('sheet');
  const [starting, setStarting] = useState(false);
  const [error, setError] = useState('');
  const [autoAdvancedId, setAutoAdvancedId] = useState('');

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
        setPresets(res.presets);
        setChosenPreset((old) => old || res.presets[0]?.id || '');
      })
      .catch(() => {});
    void refreshRuns();
  }, [refreshRuns]);

  useEffect(() => {
    if (!activeId) {
      setDetail(null);
      return;
    }
    let stopped = false;
    let timer: number;
    const poll = async () => {
      try {
        const next = await intentApi.detail(activeId);
        if (stopped) return;
        setDetail(next);
        if (LIVE_INTENT.has(next.status.state)) {
          timer = window.setTimeout(poll, 1200);
        } else {
          void refreshRuns();
          if (
            autoChain &&
            next.status.state === 'succeeded' &&
            next.planner_compatible &&
            autoAdvancedId !== next.id
          ) {
            setAutoAdvancedId(next.id);
            void onContinueToPlanner(next.id, next.contract_yaml);
          }
        }
      } catch (err) {
        if (!stopped) setError(String(err instanceof Error ? err.message : err));
      }
    };
    void poll();
    return () => {
      stopped = true;
      window.clearTimeout(timer);
    };
  }, [activeId, autoChain, autoAdvancedId, onContinueToPlanner, refreshRuns]);

  const handleCompile = async () => {
    setStarting(true);
    setError('');
    try {
      const res =
        mode === 'preset'
          ? await intentApi.startPreset(chosenPreset)
          : await intentApi.startRequest({ text: requestText });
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
    (mode === 'preset' ? Boolean(chosenPreset) : Boolean(requestText.trim()));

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

        <div className="sf-mode-tabs" role="tablist">
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'preset'}
            className={`sf-mode-tab ${mode === 'preset' ? 'is-active' : ''}`}
            onClick={() => setMode('preset')}
            data-testid="sf-intent-mode-preset"
          >
            {t('softwareFactory.intent.modePreset')}
          </button>
          <button
            type="button"
            role="tab"
            aria-selected={mode === 'custom'}
            className={`sf-mode-tab ${mode === 'custom' ? 'is-active' : ''}`}
            onClick={() => setMode('custom')}
            data-testid="sf-intent-mode-custom"
          >
            {t('softwareFactory.intent.modeCustom')}
          </button>
        </div>

        {mode === 'preset' ? (
          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            <label className="factory-planner-field">
              <span>{t('softwareFactory.intent.presetLabel')}</span>
              <select
                value={chosenPreset}
                onChange={(e) => setChosenPreset(e.target.value)}
                data-testid="sf-intent-preset-select"
              >
                {presets.map((p) => (
                  <option key={p.id} value={p.id}>
                    {p.id} {p.source === 'ontology_example' ? '(ontology example)' : ''}
                  </option>
                ))}
              </select>
            </label>
            {selectedPreset && (
              <div className="factory-planner-requirement" style={{ fontSize: 12.5 }}>
                {selectedPreset.objective && <p style={{ margin: '0 0 6px' }}>{selectedPreset.objective}</p>}
                <div className="factory-muted">
                  ID: <code>{selectedPreset.id}</code>
                  {selectedPreset.target ? ` · Target: ${selectedPreset.target}` : ''}
                </div>
              </div>
            )}
          </div>
        ) : (
          <label className="factory-planner-field">
            <span>{t('softwareFactory.intent.requestLabel')}</span>
            <textarea
              className="planner-json-textarea"
              style={{ minHeight: 130 }}
              value={requestText}
              onChange={(e) => setRequestText(e.target.value)}
              placeholder={t('softwareFactory.intent.requestPlaceholder')}
              data-testid="sf-intent-request-textarea"
            />
          </label>
        )}

        <button
          type="button"
          className="factory-story-launch-button"
          disabled={!canCompile}
          onClick={() => void handleCompile()}
          data-testid="sf-intent-compile-btn"
        >
          {starting ? t('softwareFactory.intent.compiling') : t('softwareFactory.intent.compileBtn')}
        </button>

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

        {!detail ? (
          <div className="sf-card">
            <h2 style={{ margin: '0 0 6px', fontSize: 16 }}>{t('softwareFactory.intent.title')}</h2>
            <p className="factory-muted" style={{ margin: 0 }}>
              {t('softwareFactory.intent.empty')}
            </p>
            {env?.doctor_output && (
              <pre className="sf-code-block" style={{ marginTop: 12 }}>
                {env.doctor_output}
              </pre>
            )}
          </div>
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
                  {detail.status.state === 'succeeded' && (
                    <span className="planner-badge is-good" data-testid="sf-intent-zero-findings">
                      <CheckCircle2 size={12} style={{ marginRight: 4, verticalAlign: '-2px' }} aria-hidden />
                      {t('softwareFactory.intent.zeroFindings')}
                    </span>
                  )}
                  {detail.planner_compatible && (
                    <span className="planner-badge is-good" data-testid="sf-intent-planner-compatible">
                      {t('softwareFactory.intent.plannerReady')}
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
            </div>

            {detail.status.state === 'succeeded' && detail.planner_compatible && (
              <div className="sf-banner-good" data-testid="sf-intent-handoff-banner">
                <div>
                  <strong>schema: intent.contract/2 · Verified & Ready for Stage 2 Formal Planner</strong>
                  <p className="factory-muted" style={{ margin: '4px 0 0', fontSize: 12.5 }}>
                    {detail.contract_summary?.objective ?? '16/16 ontology & contract checks passed with zero findings.'}
                  </p>
                </div>
                <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className="planner-btn is-primary"
                    onClick={() => void onContinueToPlanner(detail.id, detail.contract_yaml)}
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
}: {
  selectedRunId?: string;
  incomingPlanId?: string;
  incomingIntentId?: string;
}) {
  const { i18n } = useTranslation();
  const t = useMemo(() => i18n.getFixedT('en'), [i18n]);
  const [verifiedPlans, setVerifiedPlans] = useState<PlanSummary[]>([]);
  const [chosenPlanId, setChosenPlanId] = useState(incomingPlanId ?? '');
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
      const [schedRes, planRes] = await Promise.all([schedulerApi.runs(), plannerApi.runs()]);
      setRuns(schedRes.runs);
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

  useEffect(() => {
    if (!activeRunId) {
      setDetail(null);
      return;
    }
    void loadDetail(activeRunId);
    const timer = window.setInterval(() => void loadDetail(activeRunId), 3000);
    return () => window.clearInterval(timer);
  }, [activeRunId, loadDetail]);

  const handleInitFromPlan = async () => {
    if (!chosenPlanId) return;
    setBusyAction(true);
    setError('');
    try {
      const res = await schedulerApi.initFromPlan(chosenPlanId, incomingIntentId);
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
              <button
                type="button"
                className="planner-btn is-primary"
                disabled={!chosenPlanId || busyAction}
                onClick={() => void handleInitFromPlan()}
                data-testid="sf-scheduler-init-btn"
                style={{ justifyContent: 'center' }}
              >
                {busyAction ? t('softwareFactory.scheduler.initializing') : t('softwareFactory.scheduler.initBtn')}
              </button>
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
                      : `${r.finalized_count} finalized · ${r.counts.runnable} runnable`}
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
        {error && (
          <div className="factory-error" role="alert">
            {error}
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
                  <p className="factory-story-kicker" style={{ margin: 0 }}>Run {detail.run_id}</p>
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
