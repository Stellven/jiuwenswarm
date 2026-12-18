import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { FileText, Pause, Play, Plug, RefreshCw, RotateCcw, Search, Settings, SkipForward, Sparkles } from 'lucide-react';
import { cockpitHref, optimizeHref, type CockpitLoop } from '../softwareFactoryNav';
import { ArtifactModal } from './ArtifactModal';
import { CcFactoryPanel, type CcFactorySubTab } from './CcFactoryPanel';
import { CockpitKpiBar } from './CockpitKpiBar';
import { ConnectLabModal } from './ConnectLabModal';
import { FactoryOverviewPanel, type FactorySubTab } from './FactoryOverviewPanel';
import { LabWorkbenchPanel } from './LabWorkbenchPanel';
import { LineageInspectorModal } from './LineageInspectorModal';
import { LineageRelayDrawer } from './LineageRelayDrawer';
import { LiveBenchmarkingPage, type BenchmarkFocusDim } from './LiveBenchmarkingPage';
import { RsiControlDeckPanel } from './RsiControlDeckPanel';
import { ThreeLoopFlywheelCanvas } from './ThreeLoopFlywheelCanvas';
import { ParallelRepoFactoryPanel } from './trackB/ParallelRepoFactoryPanel';
import { computeRepoFactoryBenchmark, formatTrackBNavBadge } from './trackB/trackBApi';
import { useTrackBRuns } from './trackB/useTrackBRuns';
import {
  cockpitApi,
  type CockpitLineage,
  type LiveBenchmarkPoint,
} from './cockpitApi';
import {
  E2E_STEPS,
  ROOFLINE_STRATUM_META,
  buildCockpitArtifact,
  capabilityBadgeMeta,
  deriveCompletedStep,
  describeStepDetail,
  findMatchingLineage,
  rsiConnectionLabel,
  resolveActiveHardwareProfile,
  bestWaveBenchmark,
  scopedLabSeries,
  scopedWaveCandidates,
  type CockpitArtifactKind,
  type CockpitArtifactPayload,
  type CockpitLoopTab,
  type HardwareProfileId,
  type LabSubTab,
  type RsiSubTab,
} from './cockpitModel';
import { useCockpitSnapshot } from './useCockpitSnapshot';
import './cockpit.css';

interface CockpitShellProps {
  initialLoop?: CockpitLoop;
  initialSub?: string;
  initialTrace?: string;
  renderFactoryStage?: (stage: 'intent' | 'planner' | 'scheduler') => ReactNode;
}

const VALID_BENCH_SUBS = new Set([
  'all',
  'q4_k_m',
  'q2_k',
  'iq2_xs',
  'mxfp4',
  'smoke',
  'other',
  'decode',
  'ttft',
  'mem',
  'quality',
  'p99',
  'repo_factory',
]);
const VALID_FACTORY_SUBS = new Set(['summary', 'intent', 'planner', 'scheduler']);
const VALID_LAB_SUBS = new Set(['split', 'manager', 'agent', 'reports']);
const VALID_RSI_SUBS = new Set(['deck', 'observer', 'orchestrator', 'iterator']);
const VALID_CC_FACTORY_SUBS = new Set(['catalog', 'ingest', 'receipts']);

export function CockpitShell({
  initialLoop = 'overview',
  initialSub,
  initialTrace = '',
  renderFactoryStage,
}: CockpitShellProps) {
  const { snapshot, loading, error, paused, togglePaused, pollIntervalMs, refresh } = useCockpitSnapshot();

  const [benchmarkProfile, setBenchmarkProfile] = useState<HardwareProfileId | null>(null);
  const [tab, setTabState] = useState<CockpitLoopTab>(initialLoop);
  const [connectLabOpen, setConnectLabOpen] = useState(false);
  const trackB = useTrackBRuns(tab === 'track_b');
  const repoBench = useMemo(() => computeRepoFactoryBenchmark(trackB.runs), [trackB.runs]);
  const [benchSub, setBenchSub] = useState<BenchmarkFocusDim>(
    initialLoop === 'benchmark' && initialSub && VALID_BENCH_SUBS.has(initialSub)
      ? (initialSub as BenchmarkFocusDim)
      : 'all',
  );
  const [factorySub, setFactorySub] = useState<FactorySubTab>(
    initialLoop === 'factory' && initialSub && VALID_FACTORY_SUBS.has(initialSub)
      ? (initialSub as FactorySubTab)
      : 'summary',
  );
  const [labSub, setLabSub] = useState<LabSubTab>(
    initialLoop === 'lab' && initialSub && VALID_LAB_SUBS.has(initialSub)
      ? (initialSub as LabSubTab)
      : 'split',
  );
  const [selectedLabRequestId, setSelectedLabRequestId] = useState<string | null>(null);
  const [rsiSub, setRsiSub] = useState<RsiSubTab>(
    initialLoop === 'rsi' && initialSub && VALID_RSI_SUBS.has(initialSub)
      ? (initialSub as RsiSubTab)
      : 'deck',
  );
  const [ccFactorySub, setCcFactorySub] = useState<CcFactorySubTab>(
    initialLoop === 'cc_factory' && initialSub && VALID_CC_FACTORY_SUBS.has(initialSub)
      ? (initialSub as CcFactorySubTab)
      : 'catalog',
  );
  const [rsiSettingsOpen, setRsiSettingsOpen] = useState<boolean>(false);

  const [traceQuery, setTraceQuery] = useState<string>(initialTrace);
  const [resolvedTraceLineage, setResolvedTraceLineage] = useState<CockpitLineage | null>(null);
  const [lineageModalOpen, setLineageModalOpen] = useState<boolean>(false);
  const [replayActive, setReplayActive] = useState<boolean>(false);
  const [replaySpeed, setReplaySpeed] = useState<1 | 2>(1);
  const [selectedCycleIndex, setSelectedCycleIndex] = useState<number | null>(null);
  const [manualStep, setManualStep] = useState<number | null>(null);
  const [modalArtifact, setModalArtifact] = useState<CockpitArtifactPayload | null>(null);
  const [toast, setToast] = useState<string | null>(null);

  const showToast = useCallback((msg: string) => {
    setToast(msg);
    window.setTimeout(() => {
      setToast((cur) => (cur === msg ? null : cur));
    }, 3200);
  }, []);

  // Sync external hash changes into local state
  useEffect(() => {
    setTabState(initialLoop);
    if (initialSub) {
      if (initialLoop === 'benchmark' && VALID_BENCH_SUBS.has(initialSub)) {
        setBenchSub(initialSub as BenchmarkFocusDim);
      } else if (initialLoop === 'factory' && VALID_FACTORY_SUBS.has(initialSub)) {
        setFactorySub(initialSub as FactorySubTab);
      } else if (initialLoop === 'lab' && VALID_LAB_SUBS.has(initialSub)) {
        setLabSub(initialSub as LabSubTab);
      } else if (initialLoop === 'rsi' && VALID_RSI_SUBS.has(initialSub)) {
        setRsiSub(initialSub as RsiSubTab);
      } else if (initialLoop === 'cc_factory' && VALID_CC_FACTORY_SUBS.has(initialSub)) {
        setCcFactorySub(initialSub as CcFactorySubTab);
      }
    }
  }, [initialLoop, initialSub]);

  useEffect(() => {
    if (initialTrace !== undefined) {
      setTraceQuery(initialTrace);
    }
  }, [initialTrace]);

  const navigate = useCallback(
    (nextTab: CockpitLoopTab, nextSub?: string) => {
      setTabState(nextTab);
      if (nextSub) {
        if (nextTab === 'benchmark' && VALID_BENCH_SUBS.has(nextSub)) {
          setBenchSub(nextSub as BenchmarkFocusDim);
        } else if (nextTab === 'factory' && VALID_FACTORY_SUBS.has(nextSub)) {
          setFactorySub(nextSub as FactorySubTab);
        } else if (nextTab === 'lab' && VALID_LAB_SUBS.has(nextSub)) {
          setLabSub(nextSub as LabSubTab);
        } else if (nextTab === 'rsi' && VALID_RSI_SUBS.has(nextSub)) {
          setRsiSub(nextSub as RsiSubTab);
        } else if (nextTab === 'cc_factory' && VALID_CC_FACTORY_SUBS.has(nextSub)) {
          setCcFactorySub(nextSub as CcFactorySubTab);
        }
      }
      const nextHash = cockpitHref(nextTab, {
        sub: nextSub,
        trace: traceQuery.trim() || undefined,
      });
      if (window.location.hash !== nextHash) {
        window.location.hash = nextHash;
      }
    },
    [traceQuery],
  );

  const series = useMemo(
    () => snapshot?.live_benchmark.series ?? [],
    [snapshot?.live_benchmark.series],
  );
  const activeSeriesIndex = useMemo(() => {
    if (series.length === 0) return -1;
    const q = traceQuery.trim().toLowerCase();
    if (q) {
      const hitIdx = series.findIndex((pt) =>
        [
          pt.generation_label,
          pt.task_id,
          pt.intent_run_id,
          pt.plan_id,
          pt.run_id,
          pt.release_digest,
          pt.lab_request_id,
          pt.report_sha256,
          pt.rsi_driver?.diagnosis_key,
        ].some((v) => v && v.toLowerCase().includes(q)),
      );
      if (hitIdx >= 0) return hitIdx;
    }
    if (selectedCycleIndex !== null && selectedCycleIndex >= 0 && selectedCycleIndex < series.length) {
      return selectedCycleIndex;
    }
    return series.length - 1;
  }, [selectedCycleIndex, series, traceQuery]);

  const selectedPoint: LiveBenchmarkPoint | null =
    activeSeriesIndex >= 0 ? series[activeSeriesIndex] : null;

  const selectedLineage = useMemo(() => {
    if (resolvedTraceLineage && traceQuery.trim()) return resolvedTraceLineage;
    return findMatchingLineage(snapshot, selectedPoint, traceQuery);
  }, [resolvedTraceLineage, snapshot, selectedPoint, traceQuery]);

  const completedStep = useMemo(
    () => deriveCompletedStep(selectedLineage, selectedPoint),
    [selectedLineage, selectedPoint],
  );

  const activeStep = manualStep !== null ? manualStep : completedStep;
  const activeStepObj = E2E_STEPS[activeStep] ?? E2E_STEPS[0];

  const handleStepNext = useCallback(() => {
    setReplayActive(false);
    const base = manualStep !== null ? manualStep : completedStep;
    const next = (base + 1) % E2E_STEPS.length;
    setManualStep(next);
    const nextObj = E2E_STEPS[next];
    if (nextObj) {
      navigate(nextObj.tab, nextObj.sub);
    }
  }, [completedStep, manualStep, navigate]);

  const handleToggleReplay = useCallback(() => {
    if (replayActive) {
      setReplayActive(false);
      setManualStep(null);
      setSelectedCycleIndex(null);
      showToast('Exited REPLAY mode — resumed LIVE telemetry view');
      return;
    }
    if (series.length === 0) {
      showToast('No recorded benchmark cycles in backend yet to replay — keeping honest LIVE standby');
      return;
    }
    setSelectedCycleIndex(0);
    setManualStep(0);
    setReplayActive(true);
    showToast(`Started REPLAY across ${series.length} recorded cycle(s)`);
  }, [replayActive, series.length, showToast]);

  useEffect(() => {
    if (!replayActive || series.length === 0) return undefined;
    const intervalMs = replaySpeed === 2 ? 900 : 1800;
    const timer = window.setInterval(() => {
      setManualStep((prevStep) => {
        const curStep = prevStep ?? 0;
        if (curStep < E2E_STEPS.length - 1) {
          return curStep + 1;
        }
        setSelectedCycleIndex((prevCycle) => {
          const curCycle = prevCycle ?? 0;
          return (curCycle + 1) % series.length;
        });
        return 0;
      });
    }, intervalMs);
    return () => window.clearInterval(timer);
  }, [replayActive, replaySpeed, series.length]);

  const handleTraceSubmit = useCallback(async () => {
    const ref = traceQuery.trim();
    if (!ref) {
      setResolvedTraceLineage(null);
      setLineageModalOpen(false);
      return;
    }
    try {
      const chain = await cockpitApi.getLineage(ref);
      setResolvedTraceLineage(chain);
      setLineageModalOpen(true);
      showToast(`Located cross-loop lineage ${chain.lineage_id}`);
    } catch {
      setResolvedTraceLineage(null);
      if (selectedLineage) {
        setLineageModalOpen(true);
        showToast(`Showing closest local lineage match for "${ref}"`);
      } else {
        showToast(`No cross-loop lineage found in backend for "${ref}"`);
      }
    }
  }, [selectedLineage, showToast, traceQuery]);

  const handleOpenArtifact = useCallback(
    (kind: CockpitArtifactKind, pointOverride?: LiveBenchmarkPoint) => {
      const targetPoint = pointOverride ?? selectedPoint;
      const targetLineage = pointOverride
        ? findMatchingLineage(snapshot, pointOverride, '')
        : selectedLineage;
      setModalArtifact(buildCockpitArtifact(kind, snapshot, targetPoint, targetLineage));
    },
    [selectedLineage, selectedPoint, snapshot],
  );

  const benchmarkHw = useMemo(
    () => resolveActiveHardwareProfile(snapshot, benchmarkProfile),
    [snapshot, benchmarkProfile],
  );
  const benchmarkStrata = benchmarkHw.profile.id === 'bluezone-sm89'
    ? ([['q4_k_m', 'Q4_K_M'], ['q2_k', 'Q2_K'], ['smoke', 'Smoke / Ref']] as const)
    : (['iq2_xs', 'mxfp4', 'smoke'] as const).map((key) => [key, ROOFLINE_STRATUM_META[key].label] as const);
  const activeBenchmarkFocus = (
    ['q4_k_m', 'q2_k', 'iq2_xs', 'mxfp4'].includes(benchSub) &&
    !benchmarkStrata.some(([key]) => key === benchSub)
  ) ? 'all' : benchSub;
  const navProfile = benchmarkHw.profile;
  const peakWave = bestWaveBenchmark(
    (snapshot?.cdr_waves?.waves ?? []).flatMap((wave) => scopedWaveCandidates(wave, navProfile)),
    (candidate) => candidate,
  );
  const latestDecodeDim = scopedLabSeries(snapshot, navProfile).filter((point) => point.measured).at(-1)?.dimensions.decode;
  const benchmarkNavBadge = navProfile.id === 'bluezone-sm89'
    ? peakWave?.decode_tok_s != null ? `${peakWave.decode_tok_s.toFixed(1)} tok/s` : 'Pending'
    : latestDecodeDim?.measured ? latestDecodeDim.raw_display : 'Pending';
  const rsi = snapshot?.loops.rsi;
  const rsiConnection = rsiConnectionLabel(rsi?.status, { loading, error, paused });
  const pendingApprovals = rsiConnection === 'Synced' ? (snapshot?.kpi.rsi.pending_approvals ?? 0) : 0;

  const allLive =
    snapshot?.kpi.factory.status === 'live' &&
    snapshot?.kpi.lab.status === 'live' &&
    rsiConnection === 'Synced';

  const trackBBadge = useMemo(
    () => formatTrackBNavBadge(trackB.runs, trackB.online),
    [trackB.online, trackB.runs],
  );

  const navItems: Array<{
    id: CockpitLoopTab;
    label: string;
    activeCls: string;
    badge?: string;
    alert?: boolean;
  }> = [
    { id: 'overview', label: 'Overview', activeCls: 'active-overview' },
    {
      id: 'benchmark',
      label: 'Live Benchmarking',
      activeCls: 'active-benchmark',
      badge: benchmarkNavBadge,
    },
    { id: 'factory', label: 'Software Factory', activeCls: 'active-factory' },
    { id: 'lab', label: 'Lab', activeCls: 'active-lab' },
    {
      id: 'rsi',
      label: 'RSI',
      activeCls: 'active-rsi',
      badge: pendingApprovals > 0 ? `${rsiConnection} · ${pendingApprovals} pending` : rsiConnection,
      alert: pendingApprovals > 0,
    },
    {
      id: 'cc_factory',
      label: 'CC Factory',
      activeCls: 'active-factory',
    },
    {
      id: 'track_b',
      label: 'Parallel Repo Factory',
      activeCls: 'active-benchmark',
      badge: trackBBadge.text,
      alert: trackBBadge.alert,
    },
  ];

  const stepLoopColor = activeStepObj.loop === 0 ? '#2563eb' : activeStepObj.loop === 1 ? '#059669' : '#7c3aed';
  const labBadge = capabilityBadgeMeta(snapshot?.kpi.lab.status ?? 'degraded_offline');

  return (
    <div className="sf-cockpit" data-testid="unified-cockpit-shell" data-appearance="light">
      {/* ==================== TIER-1 TOP COMMAND BAR ==================== */}
      <header className="ck-topbar" data-testid="cockpit-topbar">
        <div className="ck-brand">
          <div className="ck-brand-mark" aria-hidden="true">
            <svg width="18" height="18" viewBox="0 0 24 24" fill="none">
              <circle cx="8" cy="8.5" r="4.2" stroke="#ffffff" strokeWidth="2.1" />
              <circle cx="16" cy="8.5" r="4.2" stroke="#a7f3d0" strokeWidth="2.1" />
              <circle cx="12" cy="15.8" r="4.2" stroke="#e9d5ff" strokeWidth="2.1" />
            </svg>
          </div>
          <div>
            <div className="ck-brand-title">Software Factory Lab RSI Cockpit</div>
            <div className="ck-brand-sub">Autonomous Build · Hardware Truth · Self-Evolution</div>
          </div>
        </div>

        <nav className="ck-main-nav" aria-label="3-Loop Cockpit Navigation" data-testid="cockpit-main-nav">
          {navItems.map((it) => (
            <button
              key={it.id}
              type="button"
              className={`ck-nav-btn ${tab === it.id ? it.activeCls : ''}`}
              onClick={() => navigate(it.id)}
              data-testid={`cockpit-nav-${it.id}`}
            >
              <span>{it.label}</span>
              {it.badge && (
                <span className={`ck-nav-badge ${it.alert ? 'ck-nav-badge-alert' : ''}`}>{it.badge}</span>
              )}
            </button>
          ))}
        </nav>

        <div className="ck-topbar-right">
          <div className="ck-trace-wrap">
            <span className="ck-trace-icon" aria-hidden="true">
              <Search size={11} />
            </span>
            <input
              type="search"
              className="ck-trace-input"
              aria-label="Search by trace ID or SHA-256"
              placeholder="Trace ID / SHA-256"
              value={traceQuery}
              onChange={(e) => setTraceQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void handleTraceSubmit();
              }}
              data-testid="factory-runs-cockpit-trace-search"
            />
          </div>

          <div className="ck-sim-bar" title="Live Polling, Step Spotlight & Retained History Replay">
            <button
              type="button"
              className={`ck-sim-btn ${!paused && !replayActive ? 'is-live' : ''}`}
              onClick={() => {
                if (replayActive) {
                  setReplayActive(false);
                  setManualStep(null);
                  setSelectedCycleIndex(null);
                } else {
                  togglePaused();
                }
              }}
              data-testid="cockpit-poll-toggle"
            >
              {paused || replayActive ? <Play size={11} aria-hidden /> : <Pause size={11} aria-hidden />}
              <span>{replayActive ? 'Exit Replay' : paused ? 'Paused' : 'Live'}</span>
            </button>
            <button
              type="button"
              className="ck-sim-btn"
              onClick={handleStepNext}
              title="Inspect next E2E step (1/8 -> 8/8)"
              data-testid="cockpit-step-btn"
            >
              <SkipForward size={11} aria-hidden />
              <span>Step</span>
            </button>
            <button
              type="button"
              className={`ck-sim-btn ${replayActive ? 'is-replay' : ''}`}
              onClick={handleToggleReplay}
              title="Replay retained real benchmark cycles step-by-step"
              data-testid="cockpit-replay-btn"
            >
              <RotateCcw size={11} aria-hidden />
              <span>{replayActive ? 'Replaying' : 'Replay'}</span>
            </button>
            {replayActive && (
              <button
                type="button"
                className="ck-sim-btn"
                onClick={() => setReplaySpeed((s) => (s === 1 ? 2 : 1))}
                title="Toggle replay speed"
                data-testid="cockpit-replay-speed"
              >
                <span>{replaySpeed}×</span>
              </button>
            )}
            <button
              type="button"
              className="ck-sim-btn"
              onClick={() => void refresh()}
              title="Refresh snapshot immediately"
              data-testid="cockpit-refresh-btn"
            >
              <RefreshCw size={11} aria-hidden />
            </button>
            <button
              type="button"
              className="ck-sim-btn"
              onClick={() => {
                window.location.hash = optimizeHref();
              }}
              title="Switch to Simple 3-Step Optimize My Model view"
              data-testid="cockpit-simple-mode-btn"
            >
              <Sparkles size={11} aria-hidden />
              <span>Simple Mode</span>
            </button>
            <button
              type="button"
              className="ck-sim-btn"
              onClick={() => setConnectLabOpen(true)}
              title="Configure and test remote GPU Lab & model endpoint"
              data-testid="cockpit-connect-lab-btn"
            >
              <Plug size={11} aria-hidden />
              <span>Connect Lab</span>
            </button>
          </div>

          <span
            className={`ck-live-pill ${replayActive ? 'is-replay' : allLive ? '' : 'is-degraded'}`}
            title={
              replayActive
                ? `REPLAYING retained history (${replaySpeed}x) — click Exit Replay for live view`
                : `Polling every ${(pollIntervalMs / 1000).toFixed(1)}s`
            }
            data-testid="cockpit-heartbeat"
          >
            <span className="ck-pulse-dot" />
            <span className="ck-mono">
              {replayActive ? 'REPLAY · ' : ''}
              {selectedPoint?.generation_label ?? 'Standby'} · {activeStep + 1}/8
              {activeStep === 5 &&
              selectedLineage?.rsi_handoffs?.[0] &&
              typeof (selectedLineage.rsi_handoffs[0] as Record<string, unknown>).state === 'string'
                ? ` (${String((selectedLineage.rsi_handoffs[0] as Record<string, unknown>).state)})`
                : ''}
            </span>
          </span>
        </div>
      </header>

      {/* ==================== TIER-2 SUB-NAVIGATION BAR (44px) ==================== */}
      <div className="ck-subbar" data-testid="cockpit-subbar">
        {tab === 'overview' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">Active Round:</span>
              {series.length === 0 ? (
                <span className="ck-pill ck-pill-muted">No deliveries yet</span>
              ) : (
                series.slice(-6).map((item) => {
                  const idx = item.cycle - 1;
                  const isSelected = idx === activeSeriesIndex;
                  const isBlocked = item.measured && !item.guard_passed;
                  return (
                    <button
                      key={item.delivery_id ?? item.cycle}
                      type="button"
                      className={`ck-sub-btn ${isSelected ? (isBlocked ? 'on-danger' : 'on-l2') : ''}`}
                      onClick={() => {
                        setSelectedCycleIndex(idx);
                        setManualStep(null);
                      }}
                    >
                      {item.generation_label}
                      {item.measured && item.composite_pct !== null ? ` (RSI ${item.composite_pct.toFixed(1)}%)` : ''}
                    </button>
                  );
                })
              )}
            </div>
            <div className="ck-overview-actions">
              <span className="ck-sub-meta ck-mono" style={{ color: stepLoopColor }}>
                {(snapshot?.kpi.factory.active_schedulers ?? 0) > 0
                  ? `● ${snapshot?.kpi.factory.active_schedulers} Live Factory Runs · `
                  : '● '}
                {activeStepObj.title}
                {activeStep === 5 &&
                selectedLineage?.rsi_handoffs?.[0] &&
                typeof (selectedLineage.rsi_handoffs[0] as Record<string, unknown>).state === 'string'
                  ? ` · ${String((selectedLineage.rsi_handoffs[0] as Record<string, unknown>).state)}`
                  : ''}
              </span>
              <button
                type="button"
                className="ck-btn ck-btn-l1"
                onClick={() => navigate('factory', 'intent')}
                data-testid="factory-runs-open-run-launcher"
              >
                Start a run
              </button>
            </div>
          </>
        )}

        {tab === 'benchmark' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">Grouping Stratum:</span>
              <button
                type="button"
                className={`ck-sub-btn ${activeBenchmarkFocus === 'all' ? 'on-bench' : ''}`}
                onClick={() => {
                  setBenchSub('all');
                  navigate('benchmark', 'all');
                }}
                data-testid="factory-runs-stratum-all"
                aria-pressed={activeBenchmarkFocus === 'all'}
              >
                All Strata
              </button>
              {benchmarkStrata.map(([stratumKey, label]) => (
                <button
                  key={stratumKey}
                  type="button"
                  className={`ck-sub-btn ${activeBenchmarkFocus === stratumKey ? 'on-bench' : ''}`}
                  onClick={() => {
                    setBenchSub(stratumKey);
                    navigate('benchmark', stratumKey);
                  }}
                  data-testid={`factory-runs-stratum-${stratumKey}`}
                  aria-pressed={activeBenchmarkFocus === stratumKey}
                >
                  {label}
                </button>
              ))}
              <button
                type="button"
                className={`ck-sub-btn ${benchSub === 'repo_factory' ? 'on-l2' : ''}`}
                onClick={() => {
                  setBenchSub('repo_factory');
                  navigate('benchmark', 'repo_factory');
                }}
                data-testid="factory-runs-stratum-repo-factory"
                aria-pressed={activeBenchmarkFocus === 'repo_factory'}
              >
                Track B x86 ({repoBench.latest ? `${repoBench.latest.decodeTokS.toFixed(1)} tok/s` : 'N/A'})
              </button>
            </div>
            <span className="ck-sub-meta ck-mono" style={{ color: '#b45309' }}>
              Log-Log Roofline · Throughput (／￣￣￣) &amp; TTFT Bound (＼＿＿＿) · Pareto + 4 Gates
            </span>
          </>
        )}

        {tab === 'factory' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">Tier-2 Components:</span>
              {(
                [
                  ['summary', 'Pipeline Summary'],
                  ['intent', '1. Intent (Contract)'],
                  ['planner', '2. Planner (TaskGraph)'],
                  ['scheduler', '3. Scheduler (Build & Seal)'],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className={`ck-sub-btn ${factorySub === id ? 'on-l1' : ''}`}
                  onClick={() => {
                    setFactorySub(id);
                    navigate('factory', id);
                  }}
                >
                  {label}
                </button>
              ))}
            </div>
            <span className="ck-sub-meta ck-mono" style={{ color: '#2563eb' }}>
              {snapshot?.kpi.factory.sealed_release_count ?? 0} sealed releases · {snapshot?.kpi.factory.delivery_count ?? 0} deliveries → Lab Manager
            </span>
          </>
        )}

        {tab === 'lab' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">Tier-2 Components:</span>
              {(
                [
                  ['split', 'Manager × Agent Split'],
                  ['manager', 'Lab Manager (Mailbox & Custody)'],
                  ['agent', 'Lab Agent (Spark Hardware)'],
                  ['reports', 'Verified Reports & Arms'],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className={`ck-sub-btn ${labSub === id ? 'on-l2' : ''}`}
                  onClick={() => {
                    setLabSub(id);
                    navigate('lab', id);
                  }}
                >
                  {label}
                </button>
              ))}
            </div>
            <span className={`ck-pill ${labBadge.pillClass}`}>Lab Status: {labBadge.label}</span>
          </>
        )}

        {tab === 'rsi' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">Tier-2 Components:</span>
              {(
                [
                  ['deck', 'RSI activity'],
                  ['observer', '1. Observer & Factory Map'],
                  ['orchestrator', '2. Orchestrator & Approvals'],
                  ['iterator', '3. Iterator (A2–A4 Engine)'],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className={`ck-sub-btn ${rsiSub === id ? 'on-l3' : ''}`}
                  data-testid={`factory-runs-rsi-subtab-${id}`}
                  aria-pressed={rsiSub === id}
                  onClick={() => {
                    setRsiSub(id);
                    navigate('rsi', id);
                  }}
                >
                  {label}
                </button>
              ))}
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexShrink: 0 }}>
              {rsiConnection === 'Synced' && typeof snapshot?.kpi.rsi.codex_tokens_remaining === 'number' && (
                <span className="ck-mono">Budget {snapshot.kpi.rsi.codex_tokens_remaining.toLocaleString()} tokens</span>
              )}
              <button
                type="button"
                className="ck-btn ck-btn-ghost"
                style={{ padding: '4px 10px', fontSize: 11 }}
                onClick={() => setRsiSettingsOpen(true)}
                disabled={!rsi || (rsi.status !== 'live' && rsi.status !== 'degraded_file_fallback')}
                data-testid="cockpit-rsi-settings-btn"
              >
                <Settings size={11} aria-hidden />
                <span>Settings</span>
              </button>
            </div>
          </>
        )}

        {tab === 'cc_factory' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">CC Factory:</span>
              {(
                [
                  ['catalog', '1. Catalog & ROI'],
                  ['ingest', '2. External-Repo Intake'],
                  ['receipts', '3. Qualification Receipts'],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className={`ck-sub-btn ${ccFactorySub === id ? 'on-l1' : ''}`}
                  onClick={() => {
                    setCcFactorySub(id);
                    navigate('cc_factory', id);
                  }}
                  data-testid={`cc-factory-sub-${id}`}
                >
                  {label}
                </button>
              ))}
            </div>
            <span className="ck-sub-meta ck-mono" style={{ color: '#2563eb' }}>
              Unified CCv2 Catalog · Per-CC ROI Scorecard · External-Repo Qualification
            </span>
          </>
        )}

        {tab === 'track_b' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">Track B Standalone Seam:</span>
              <span className={`ck-pill ${trackB.preflight?.reachable ? 'ck-pill-l2' : 'ck-pill-muted'}`}>
                {trackB.preflight?.reachable
                  ? `● ${trackB.preflight.hostname ?? 'Remote x86'} (${trackB.preflight.ssh_target})`
                  : '○ tcpuser01@100.95.174.50'}
              </span>
              <span className="ck-pill ck-pill-l1">
                {trackB.activeCount} active · {trackB.runs.length} total runs
              </span>
            </div>
            <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexShrink: 0 }}>
              <span className="ck-mono" style={{ fontSize: 11, color: '#475569' }}>
                Backend: {trackB.apiBase}
              </span>
              <button
                type="button"
                className="ck-btn ck-btn-ghost"
                style={{ padding: '4px 10px', fontSize: 11 }}
                onClick={() => void trackB.refreshPreflight()}
                disabled={trackB.preflightLoading}
                data-testid="cockpit-track-b-recheck-ssh"
              >
                <RefreshCw size={11} aria-hidden />
                <span>Re-check SSH</span>
              </button>
            </div>
          </>
        )}
      </div>

      {/* ==================== MAIN VIEWPORT ==================== */}
      <div className="ck-scroll">
        <main className="ck-main">
            {/* Track B parallel workspace: mounted persistently outside Track A BFF gates */}
            <div style={{ display: tab === 'track_b' ? 'block' : 'none' }}>
              <ParallelRepoFactoryPanel
                trackB={trackB}
                onOpenArtifact={(payload) => setModalArtifact(payload)}
                onNotify={showToast}
              />
            </div>

            {tab !== 'track_b' && tab !== 'rsi' && error && (
              <div className="ck-banner-notice" role="alert">
                <span>
                  <strong>Cockpit telemetry</strong> · {error}{' '}
                  {snapshot
                    ? `· Stale snapshot from ${new Date(snapshot.generated_at * 1000).toISOString()}`
                    : '· Benchmark observations unavailable'}
                </span>
                <button type="button" className="ck-btn ck-btn-ghost" onClick={() => void refresh()}>
                  Retry
                </button>
              </div>
            )}

            {/* Step Focus Spotlight Banner (when stepping or replaying) */}
            {tab !== 'track_b' && (manualStep !== null || replayActive) && (
              <div
                className={`ck-step-focus-banner loop-${activeStepObj.loop}`}
                data-testid="cockpit-step-focus-banner"
              >
                <div style={{ display: 'flex', alignItems: 'center', gap: 9, minWidth: 0, flexWrap: 'wrap' }}>
                  {replayActive && (
                    <span className="ck-pill ck-pill-amber">REPLAY HISTORY</span>
                  )}
                  <span
                    className={`ck-pill ${
                      activeStepObj.loop === 0 ? 'ck-pill-l1' : activeStepObj.loop === 1 ? 'ck-pill-l2' : 'ck-pill-l3'
                    }`}
                  >
                    ● {selectedPoint?.generation_label ?? 'Standby'} · {activeStepObj.title}
                  </span>
                  <span style={{ fontSize: 11.5, color: '#334155' }}>
                    {describeStepDetail(activeStep, selectedPoint, selectedLineage, snapshot)}
                  </span>
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexShrink: 0, flexWrap: 'wrap' }}>
                  <button
                    type="button"
                    className={`ck-src-btn ${
                      activeStepObj.loop === 1 ? 'ck-src-btn-l2' : activeStepObj.loop === 2 ? 'ck-src-btn-l3' : ''
                    }`}
                    style={{ padding: '4px 9px' }}
                    onClick={() => handleOpenArtifact(activeStepObj.artifactKind)}
                  >
                    <FileText size={10} aria-hidden />
                    <span>{activeStepObj.artifactLabel}</span>
                  </button>
                  {tab !== activeStepObj.tab && (
                    <button
                      type="button"
                      className="ck-btn ck-btn-ghost"
                      style={{ padding: '4px 9px', fontSize: 11 }}
                      onClick={() => navigate(activeStepObj.tab, activeStepObj.sub)}
                    >
                      Inspect {activeStepObj.short} →
                    </button>
                  )}
                  {tab !== 'overview' && (
                    <button
                      type="button"
                      className="ck-btn ck-btn-ghost"
                      style={{ padding: '4px 9px', fontSize: 11 }}
                      onClick={() => navigate('overview')}
                    >
                      Overview
                    </button>
                  )}
                  <button
                    type="button"
                    className={`ck-btn ${
                      activeStepObj.loop === 0 ? 'ck-btn-l1' : activeStepObj.loop === 1 ? 'ck-btn-l2' : 'ck-btn-l3'
                    }`}
                    style={{ padding: '4px 10px', fontSize: 11 }}
                    onClick={handleStepNext}
                  >
                    Next Step ⏭
                  </button>
                  <button
                    type="button"
                    className="ck-btn ck-btn-ghost"
                    style={{ padding: '4px 8px', fontSize: 11 }}
                    onClick={() => {
                      setReplayActive(false);
                      setManualStep(null);
                    }}
                  >
                    ✕
                  </button>
                </div>
              </div>
            )}

            {tab !== 'track_b' && (tab !== 'rsi' && loading && !snapshot ? (
              <div className="ck-card" style={{ textAlign: 'center', padding: 36, color: '#64748b' }}>
                Loading unified 3-Loop Cockpit telemetry…
              </div>
            ) : (
              <>
                {tab === 'overview' && (
                  <>
                    <CockpitKpiBar
                      snapshot={snapshot}
                      activeStepLabel={`Step ${activeStep + 1}/8 · ${activeStepObj.short}`}
                      activeGenLabel={selectedPoint?.generation_label ?? 'Standby'}
                      repoFactoryPct={repoBench.latest?.pct ?? null}
                      onNavigate={(next) => navigate(next)}
                    />
                    <div className="ck-overview-split">
                      <ThreeLoopFlywheelCanvas
                        snapshot={snapshot}
                        selectedPoint={selectedPoint}
                        selectedLineage={selectedLineage}
                        activeStep={activeStep}
                        completedStep={completedStep}
                        paused={paused}
                        onSelectStep={(idx) => setManualStep(idx)}
                        onNavigate={navigate}
                      />
                      <LineageRelayDrawer
                        snapshot={snapshot}
                        selectedPoint={selectedPoint}
                        selectedLineage={selectedLineage}
                        activeStep={activeStep}
                        completedStep={completedStep}
                        traceQuery={traceQuery}
                        onOpenArtifact={(kind) => handleOpenArtifact(kind)}
                        onNavigate={navigate}
                      />
                    </div>
                  </>
                )}

                {tab === 'benchmark' && (
                  <LiveBenchmarkingPage
                    snapshot={snapshot}
                    focusDim={activeBenchmarkFocus}
                    resolvedHw={benchmarkHw}
                    onChangeProfile={setBenchmarkProfile}
                    selectedCycleIndex={activeSeriesIndex >= 0 ? activeSeriesIndex : null}
                    trackBRuns={trackB.runs}
                    trackBOnline={trackB.online}
                    trackBApiBase={trackB.apiBase}
                    onChangeFocusDim={(dim) => {
                      setBenchSub(dim);
                      navigate('benchmark', dim);
                    }}
                    onSelectCycle={(idx) => {
                      setSelectedCycleIndex(idx);
                      setManualStep(null);
                    }}
                    onOpenArtifact={handleOpenArtifact}
                    onOpenTrackB={() => navigate('track_b')}
                    onOpenWaveIntake={() => {
                      setFactorySub('intent');
                      navigate('factory', 'intent');
                    }}
                  />
                )}

                {tab === 'factory' && (
                  <FactoryOverviewPanel
                    snapshot={snapshot}
                    selectedPoint={selectedPoint}
                    selectedLineage={selectedLineage}
                    launcherProfile={benchmarkHw.profile.id}
                    subTab={factorySub}
                    onChangeSubTab={(next) => {
                      setFactorySub(next);
                      navigate('factory', next);
                    }}
                    onNavigate={navigate}
                    onOpenArtifact={handleOpenArtifact}
                    renderStage={renderFactoryStage}
                  />
                )}

                {tab === 'lab' && (
                  <LabWorkbenchPanel
                    snapshot={snapshot}
                    subTab={labSub}
                    selectedRequestId={selectedLabRequestId ?? selectedPoint?.lab_request_id ?? null}
                    onSelectRequest={(reqId) => setSelectedLabRequestId(reqId)}
                    onOpenArtifact={handleOpenArtifact}
                    onNavigate={navigate}
                    onNotify={showToast}
                  />
                )}

                {tab === 'cc_factory' && (
                  <CcFactoryPanel
                    subTab={ccFactorySub}
                    onChangeSubTab={(next) => {
                      setCcFactorySub(next);
                      navigate('cc_factory', next);
                    }}
                    onOpenArtifactPayload={(payload) => setModalArtifact(payload)}
                    onNavigate={navigate}
                    onNotify={showToast}
                  />
                )}

                {tab === 'rsi' && (
                  <RsiControlDeckPanel
                    snapshot={snapshot}
                    connection={rsiConnection}
                    refreshError={error}
                    subTab={rsiSub}
                    settingsOpen={rsiSettingsOpen}
                    onCloseSettings={() => setRsiSettingsOpen(false)}
                    onOpenSettings={() => setRsiSettingsOpen(true)}
                    onChangeSubTab={(next) => {
                      setRsiSub(next);
                      navigate('rsi', next);
                    }}
                    onOpenArtifact={handleOpenArtifact}
                    onNavigate={navigate}
                    onRefresh={refresh}
                    onNotify={showToast}
                  />
                )}
              </>
            ))}
          </main>
        </div>

      <ArtifactModal artifact={modalArtifact} onClose={() => setModalArtifact(null)} onNotify={showToast} />
      <ConnectLabModal
        open={connectLabOpen}
        currentLabStatus={snapshot?.loops.lab.status ?? null}
        onClose={() => setConnectLabOpen(false)}
        onSaved={(summary) => {
          showToast(summary);
          void refresh();
        }}
      />
      <LineageInspectorModal
        lineage={resolvedTraceLineage ?? selectedLineage}
        query={traceQuery}
        open={lineageModalOpen}
        onClose={() => setLineageModalOpen(false)}
        onNavigate={navigate}
      />
      {toast && <div className="ck-toast">{toast}</div>}
    </div>
  );
}
