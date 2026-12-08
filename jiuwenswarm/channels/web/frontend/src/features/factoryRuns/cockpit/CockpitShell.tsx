import { useCallback, useEffect, useMemo, useState, type ReactNode } from 'react';
import { Pause, Play, RefreshCw, Search, SkipForward } from 'lucide-react';
import { cockpitHref, type CockpitLoop } from '../softwareFactoryNav';
import { ArtifactModal } from './ArtifactModal';
import { CockpitKpiBar } from './CockpitKpiBar';
import { FactoryOverviewPanel, type FactorySubTab } from './FactoryOverviewPanel';
import { LineageRelayDrawer } from './LineageRelayDrawer';
import { LiveBenchmarkingPage } from './LiveBenchmarkingPage';
import { ThreeLoopFlywheelCanvas } from './ThreeLoopFlywheelCanvas';
import {
  cockpitApi,
  type BenchmarkDimensionKey,
  type CockpitLineage,
  type LiveBenchmarkPoint,
} from './cockpitApi';
import {
  DIMENSION_META,
  DIMENSION_ORDER,
  E2E_STEPS,
  buildCockpitArtifact,
  capabilityBadgeMeta,
  deriveCompletedStep,
  findMatchingLineage,
  type CockpitArtifactKind,
  type CockpitArtifactPayload,
  type CockpitLoopTab,
} from './cockpitModel';
import { useCockpitSnapshot } from './useCockpitSnapshot';
import './cockpit.css';

interface CockpitShellProps {
  initialLoop?: CockpitLoop;
  initialSub?: string;
  initialTrace?: string;
  renderFactoryStage?: (stage: 'intent' | 'planner' | 'scheduler') => ReactNode;
}

const VALID_BENCH_SUBS = new Set(['all', 'decode', 'ttft', 'mem', 'quality', 'p99']);
const VALID_FACTORY_SUBS = new Set(['summary', 'intent', 'planner', 'scheduler']);
const VALID_LAB_SUBS = new Set(['split', 'manager', 'agent', 'reports']);
const VALID_RSI_SUBS = new Set(['deck', 'observer', 'orchestrator', 'iterator']);

export function CockpitShell({
  initialLoop = 'overview',
  initialSub,
  initialTrace = '',
  renderFactoryStage,
}: CockpitShellProps) {
  const { snapshot, loading, error, paused, togglePaused, pollIntervalMs, refresh } = useCockpitSnapshot();

  const [tab, setTabState] = useState<CockpitLoopTab>(initialLoop);
  const [benchSub, setBenchSub] = useState<'all' | BenchmarkDimensionKey>(
    initialLoop === 'benchmark' && initialSub && VALID_BENCH_SUBS.has(initialSub)
      ? (initialSub as 'all' | BenchmarkDimensionKey)
      : 'all',
  );
  const [factorySub, setFactorySub] = useState<FactorySubTab>(
    initialLoop === 'factory' && initialSub && VALID_FACTORY_SUBS.has(initialSub)
      ? (initialSub as FactorySubTab)
      : 'summary',
  );
  const [labSub, setLabSub] = useState<string>(
    initialLoop === 'lab' && initialSub && VALID_LAB_SUBS.has(initialSub) ? initialSub : 'split',
  );
  const [rsiSub, setRsiSub] = useState<string>(
    initialLoop === 'rsi' && initialSub && VALID_RSI_SUBS.has(initialSub) ? initialSub : 'deck',
  );

  const [traceQuery, setTraceQuery] = useState<string>(initialTrace);
  const [resolvedTraceLineage, setResolvedTraceLineage] = useState<CockpitLineage | null>(null);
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
        setBenchSub(initialSub as 'all' | BenchmarkDimensionKey);
      } else if (initialLoop === 'factory' && VALID_FACTORY_SUBS.has(initialSub)) {
        setFactorySub(initialSub as FactorySubTab);
      } else if (initialLoop === 'lab' && VALID_LAB_SUBS.has(initialSub)) {
        setLabSub(initialSub);
      } else if (initialLoop === 'rsi' && VALID_RSI_SUBS.has(initialSub)) {
        setRsiSub(initialSub);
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
          setBenchSub(nextSub as 'all' | BenchmarkDimensionKey);
        } else if (nextTab === 'factory' && VALID_FACTORY_SUBS.has(nextSub)) {
          setFactorySub(nextSub as FactorySubTab);
        } else if (nextTab === 'lab' && VALID_LAB_SUBS.has(nextSub)) {
          setLabSub(nextSub);
        } else if (nextTab === 'rsi' && VALID_RSI_SUBS.has(nextSub)) {
          setRsiSub(nextSub);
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

  const series = snapshot?.live_benchmark.series ?? [];
  const activeSeriesIndex = useMemo(() => {
    if (series.length === 0) return -1;
    if (selectedCycleIndex !== null && selectedCycleIndex >= 0 && selectedCycleIndex < series.length) {
      return selectedCycleIndex;
    }
    return series.length - 1;
  }, [selectedCycleIndex, series.length]);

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
    setManualStep((prev) => {
      const base = prev !== null ? prev : completedStep;
      return (base + 1) % E2E_STEPS.length;
    });
  }, [completedStep]);

  const handleTraceSubmit = useCallback(async () => {
    const ref = traceQuery.trim();
    if (!ref) {
      setResolvedTraceLineage(null);
      return;
    }
    try {
      const chain = await cockpitApi.getLineage(ref);
      setResolvedTraceLineage(chain);
      showToast(`Located cross-loop lineage ${chain.lineage_id}`);
    } catch {
      setResolvedTraceLineage(null);
      showToast(`No exact lineage match for "${ref}" — highlighting local matches`);
    }
  }, [showToast, traceQuery]);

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

  const latestComposite = snapshot?.live_benchmark.latest_scorecard.composite_pct ?? null;
  const latestHeadroom = snapshot?.live_benchmark.latest_scorecard.headroom_pct ?? null;
  const pendingApprovals = snapshot?.kpi.rsi.pending_approvals ?? 0;

  const allLive =
    snapshot?.kpi.factory.status === 'live' &&
    snapshot?.kpi.lab.status === 'live' &&
    snapshot?.kpi.rsi.status === 'live';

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
      badge: latestComposite !== null ? `${latestComposite.toFixed(1)}%` : 'Pending',
    },
    { id: 'factory', label: 'Software Factory', activeCls: 'active-factory' },
    { id: 'lab', label: 'Lab', activeCls: 'active-lab' },
    {
      id: 'rsi',
      label: 'RSI',
      activeCls: 'active-rsi',
      badge: pendingApprovals > 0 ? `${pendingApprovals} Pending` : snapshot?.kpi.rsi.autonomy_level ?? 'A0',
      alert: pendingApprovals > 0,
    },
  ];

  const stepLoopColor = activeStepObj.loop === 0 ? '#2563eb' : activeStepObj.loop === 1 ? '#059669' : '#7c3aed';
  const labBadge = capabilityBadgeMeta(snapshot?.kpi.lab.status ?? 'degraded_offline');
  const rsiBadge = capabilityBadgeMeta(snapshot?.kpi.rsi.status ?? 'degraded_offline');

  return (
    <div className="sf-cockpit" data-testid="unified-cockpit-shell" data-appearance="light">
      {/* ==================== TIER-1 TOP COMMAND BAR (54px) ==================== */}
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
              placeholder="Trace ID / SHA-256"
              value={traceQuery}
              onChange={(e) => setTraceQuery(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === 'Enter') void handleTraceSubmit();
              }}
              data-testid="cockpit-trace-search"
            />
          </div>

          <div className="ck-sim-bar" title="Live Polling & E2E Step Inspector">
            <button
              type="button"
              className={`ck-sim-btn ${!paused ? 'is-live' : ''}`}
              onClick={togglePaused}
              data-testid="cockpit-poll-toggle"
            >
              {paused ? <Play size={11} aria-hidden /> : <Pause size={11} aria-hidden />}
              <span>{paused ? 'Paused' : 'Live'}</span>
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
              className="ck-sim-btn"
              onClick={() => void refresh()}
              title="Refresh snapshot immediately"
              data-testid="cockpit-refresh-btn"
            >
              <RefreshCw size={11} aria-hidden />
            </button>
          </div>

          <span
            className={`ck-live-pill ${allLive ? '' : 'is-degraded'}`}
            title={`Polling every ${(pollIntervalMs / 1000).toFixed(1)}s`}
            data-testid="cockpit-heartbeat"
          >
            <span className="ck-pulse-dot" />
            <span className="ck-mono">
              {selectedPoint?.generation_label ?? 'Standby'} · {activeStep + 1}/8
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
                      {item.measured && item.composite_pct !== null ? ` (${item.composite_pct.toFixed(1)}%)` : ''}
                    </button>
                  );
                })
              )}
            </div>
            <span className="ck-sub-meta ck-mono" style={{ color: stepLoopColor }}>
              ● {activeStepObj.title}
            </span>
          </>
        )}

        {tab === 'benchmark' && (
          <>
            <div className="ck-sub-tabs">
              <span className="ck-sub-label">Benchmark Dimension:</span>
              <button
                type="button"
                className={`ck-sub-btn ${benchSub === 'all' ? 'on-bench' : ''}`}
                onClick={() => {
                  setBenchSub('all');
                  navigate('benchmark', 'all');
                }}
              >
                All-Product Composite ({latestComposite !== null ? `${latestComposite.toFixed(1)}%` : 'Pending'})
              </button>
              {DIMENSION_ORDER.map((dimKey) => {
                const dim = snapshot?.live_benchmark.latest_scorecard.dimensions[dimKey];
                return (
                  <button
                    key={dimKey}
                    type="button"
                    className={`ck-sub-btn ${benchSub === dimKey ? 'on-bench' : ''}`}
                    onClick={() => {
                      setBenchSub(dimKey);
                      navigate('benchmark', dimKey);
                    }}
                  >
                    {DIMENSION_META[dimKey].shortLabel} ({dim?.measured && dim.pct !== null ? `${dim.pct}%` : 'N/A'})
                  </button>
                );
              })}
            </div>
            <span className="ck-sub-meta ck-mono" style={{ color: '#b45309' }}>
              Roofline: 100% Max · Headroom: {latestHeadroom !== null ? `${latestHeadroom.toFixed(1)}%` : 'Awaiting Lab'}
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
                  ['deck', '3-Component Control Deck'],
                  ['observer', '1. Observer & Factory Map'],
                  ['orchestrator', '2. Orchestrator & Approvals'],
                  ['iterator', '3. Iterator (A2–A4 Engine)'],
                ] as const
              ).map(([id, label]) => (
                <button
                  key={id}
                  type="button"
                  className={`ck-sub-btn ${rsiSub === id ? 'on-l3' : ''}`}
                  onClick={() => {
                    setRsiSub(id);
                    navigate('rsi', id);
                  }}
                >
                  {label}
                </button>
              ))}
            </div>
            <span className={`ck-pill ${rsiBadge.pillClass}`}>
              RSI {snapshot?.kpi.rsi.autonomy_level ?? 'A0'} · {snapshot?.kpi.rsi.mode ?? 'Manual'}
            </span>
          </>
        )}
      </div>

      {/* ==================== MAIN VIEWPORT ==================== */}
      {tab === 'factory' && factorySub !== 'summary' && renderFactoryStage ? (
        <FactoryOverviewPanel
          snapshot={snapshot}
          subTab={factorySub}
          onChangeSubTab={(next) => {
            setFactorySub(next);
            navigate('factory', next);
          }}
          onNavigate={navigate}
          onOpenArtifact={handleOpenArtifact}
          renderStage={renderFactoryStage}
        />
      ) : (
        <div className="ck-scroll">
          <main className="ck-main">
            {error && (
              <div className="ck-banner-notice" role="alert">
                <span>
                  <strong>Cockpit BFF Notice:</strong> {error} (retaining last verified telemetry snapshot)
                </span>
                <button type="button" className="ck-btn ck-btn-ghost" onClick={() => void refresh()}>
                  Retry
                </button>
              </div>
            )}

            {loading && !snapshot ? (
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
                    focusDim={benchSub}
                    selectedCycleIndex={activeSeriesIndex >= 0 ? activeSeriesIndex : null}
                    onChangeFocusDim={(dim) => {
                      setBenchSub(dim);
                      navigate('benchmark', dim);
                    }}
                    onSelectCycle={(idx) => {
                      setSelectedCycleIndex(idx);
                      setManualStep(null);
                    }}
                    onOpenArtifact={handleOpenArtifact}
                  />
                )}

                {tab === 'factory' && (
                  <FactoryOverviewPanel
                    snapshot={snapshot}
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
                  <div className="ck-card" style={{ borderTop: '3px solid #059669' }} data-testid="cockpit-lab-preview">
                    <div className="ck-card-title">
                      <span>Loop 2 · Lab (Lab Manager × Lab Agent Live Telemetry Summary)</span>
                      <span className={`ck-pill ${labBadge.pillClass}`}>{labBadge.label}</span>
                    </div>
                    <div className="ck-grid-2" style={{ marginBottom: 12 }}>
                      <div className="ck-card">
                        <div className="ck-card-title">
                          <span>Lab Manager (:8790 Mailbox &amp; Custody)</span>
                          <span className="ck-pill ck-pill-l2">Source: {snapshot?.loops.lab.source ?? 'none'}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Queue Depth</span>
                          <span className="ck-mono">{snapshot?.kpi.lab.queue_depth ?? 0}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Verified Reports</span>
                          <span className="ck-mono">{snapshot?.kpi.lab.reported_valid_count ?? 0}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Total Tracked Requests</span>
                          <span className="ck-mono">{snapshot?.loops.lab.requests?.length ?? 0}</span>
                        </div>
                      </div>
                      <div className="ck-card">
                        <div className="ck-card-title">
                          <span>Lab Agent (Hardware Execution &amp; RSI Calls)</span>
                          <span className="ck-pill ck-pill-muted">Day 3 Full Workbench</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Running on Hardware</span>
                          <span className="ck-mono">{snapshot?.kpi.lab.running_count ?? 0}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Online Spark Devices</span>
                          <span className="ck-mono">{snapshot?.kpi.lab.online_devices ?? 0}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Diagnosis Requests Emitted</span>
                          <span className="ck-mono">{snapshot?.kpi.lab.diagnosis_requests ?? 0}</span>
                        </div>
                      </div>
                    </div>
                    {snapshot?.loops.lab.degraded_reason && (
                      <div className="ck-banner-notice">{snapshot.loops.lab.degraded_reason}</div>
                    )}
                  </div>
                )}

                {tab === 'rsi' && (
                  <div className="ck-card" style={{ borderTop: '3px solid #7c3aed' }} data-testid="cockpit-rsi-preview">
                    <div className="ck-card-title">
                      <span>Loop 3 · RSI (Observer · Orchestrator · Iterator Live Telemetry Summary)</span>
                      <span className={`ck-pill ${rsiBadge.pillClass}`}>
                        {snapshot?.kpi.rsi.autonomy_level ?? 'A0'} · {rsiBadge.label}
                      </span>
                    </div>
                    <div className="ck-grid-3" style={{ marginBottom: 12 }}>
                      <div className="ck-card">
                        <div className="ck-card-title">
                          <span>1. Observer</span>
                          <span className="ck-pill ck-pill-l2">RO</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Source</span>
                          <span className="ck-mono">{snapshot?.loops.rsi.source ?? 'none'}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Report Handoffs</span>
                          <span className="ck-mono">{snapshot?.loops.rsi.report_handoffs?.length ?? 0}</span>
                        </div>
                      </div>
                      <div className="ck-card">
                        <div className="ck-card-title">
                          <span>2. Orchestrator</span>
                          <span className="ck-pill ck-pill-l3">{snapshot?.kpi.rsi.mode ?? 'Manual'}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Pending Approvals</span>
                          <span className="ck-mono">{snapshot?.kpi.rsi.pending_approvals ?? 0}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Diagnoses Tracked</span>
                          <span className="ck-mono">{snapshot?.kpi.rsi.diagnosis_count ?? 0}</span>
                        </div>
                      </div>
                      <div className="ck-card is-dashed">
                        <div className="ck-card-title">
                          <span>3. Iterator (A2–A4)</span>
                          <span className="ck-pill ck-pill-amber">Day 4 Control Deck</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Operator Configured</span>
                          <span className="ck-mono">{snapshot?.loops.rsi.operator_configured ? 'Yes' : 'No'}</span>
                        </div>
                        <div className="ck-kv-row">
                          <span>Registered Slots</span>
                          <span className="ck-mono">
                            {(snapshot?.slots ?? []).filter((s) => s.loop === 'rsi').length}
                          </span>
                        </div>
                      </div>
                    </div>
                    {snapshot?.loops.rsi.degraded_reason && (
                      <div className="ck-banner-notice">{snapshot.loops.rsi.degraded_reason}</div>
                    )}
                  </div>
                )}
              </>
            )}
          </main>
        </div>
      )}

      <ArtifactModal artifact={modalArtifact} onClose={() => setModalArtifact(null)} onNotify={showToast} />
      {toast && <div className="ck-toast">{toast}</div>}
    </div>
  );
}
