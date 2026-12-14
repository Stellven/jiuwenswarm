import { useMemo, useState, type MouseEvent } from 'react';
import { FileText } from 'lucide-react';
import type {
  BenchmarkDimensionKey,
  CockpitSnapshot,
  LiveBenchmarkPoint,
} from './cockpitApi';
import {
  DUAL_ROOFLINE_BOUNDS,
  HARDWARE_MODEL_PROFILES,
  ROOFLINE_STRATUM_META,
  computeDualLogLogRoofline,
  computeWaveDualLogLogRoofline,
  dualLogX,
  dualLogYTtft,
  dualLogYThroughput,
  formatRooflineSubstitution,
  activeContinuousCampaign,
  continuousCampaignStatus,
  type ResolvedHardwareContext,
  type CockpitArtifactKind,
  type DualRooflinePoint,
  type HardwareProfileId,
  type RooflineStratum,
  type WaveRooflinePoint,
} from './cockpitModel';
import {
  REPO_FACTORY_ROOFLINE_SPEC,
  REPO_FACTORY_ROOFLINE_TOK_S,
  computeRepoFactoryBenchmark,
  type TrackBRun,
} from './trackB/trackBApi';
import { CdrWaveCarryoverPanel } from './CdrWaveCarryoverPanel';
import { HillClimbTrajectoryPanel } from './HillClimbTrajectoryPanel';
import { KernelProfileCard } from './KernelProfileCard';
import { RooflineCallout } from './RooflineCallout';

export type BenchmarkFocusDim = 'all' | BenchmarkDimensionKey | 'repo_factory' | 'q4_k_m' | 'q2_k' | RooflineStratum;

interface LiveBenchmarkingPageProps {
  snapshot: CockpitSnapshot | null;
  focusDim: BenchmarkFocusDim;
  resolvedHw: ResolvedHardwareContext;
  onChangeProfile: (profile: HardwareProfileId) => void;
  selectedCycleIndex: number | null;
  trackBRuns?: TrackBRun[];
  trackBOnline?: boolean;
  trackBApiBase?: string;
  onChangeFocusDim: (dim: BenchmarkFocusDim) => void;
  onSelectCycle: (seriesIdx: number) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  onOpenTrackB?: () => void;
  onOpenWaveIntake?: () => void;
}

type DualTooltipState =
  | {
      mode: 'spark';
      pane: 'throughput' | 'ttft';
      node: DualRooflinePoint;
      left: number;
      top: number;
    }
  | {
      mode: 'wave';
      pane: 'throughput' | 'ttft';
      node: WaveRooflinePoint;
      left: number;
      top: number;
    };

// NVIDIA Nsight Compute standard log10 decade ticks (1% = 0.01 -> 10% = 0.1 -> 100% = 1)
const LOG_X_TICKS: Array<{ val: number; label: string; major?: boolean }> = [
  { val: 0.01, label: '0.01', major: true },
  { val: 0.02, label: '', major: false },
  { val: 0.05, label: '', major: false },
  { val: 0.1, label: '0.1', major: true },
  { val: 0.2, label: '', major: false },
  { val: 0.5, label: '', major: false },
  { val: 1, label: '1', major: true },
  { val: 2, label: '', major: false },
  { val: 5, label: '', major: false },
  { val: 10, label: '10', major: true },
];

const LOG_Y_THR_TICKS: Array<{ val: number; label: string; major?: boolean }> = [
  { val: 1, label: '100%', major: true },
  { val: 0.5, label: '50%', major: false },
  { val: 0.2, label: '20%', major: false },
  { val: 0.1, label: '10%', major: true },
  { val: 0.05, label: '5%', major: false },
  { val: 0.02, label: '2%', major: false },
  { val: 0.01, label: '1%', major: true },
];

const LOG_Y_TTFT_TICKS: Array<{ val: number; label: string; major?: boolean }> = [
  { val: 100, label: '100×', major: true },
  { val: 50, label: '50×', major: false },
  { val: 20, label: '20×', major: false },
  { val: 10, label: '10×', major: true },
  { val: 5, label: '5×', major: false },
  { val: 2, label: '2×', major: false },
  { val: 1, label: '1×', major: true },
];

const CORE_DERIVE_DIMS: Array<'decode' | 'ttft'> = ['decode', 'ttft'];

function renderStratumMarker(
  shape: 'circle' | 'square' | 'triangle' | 'hollow',
  cx: number,
  cy: number,
  r: number,
  fill: string,
  stroke: string,
) {
  if (shape === 'square') {
    return (
      <rect
        x={cx - r}
        y={cy - r}
        width={r * 2}
        height={r * 2}
        rx={1.5}
        fill={fill}
        stroke={stroke}
        strokeWidth="1.8"
      />
    );
  }
  if (shape === 'triangle') {
    return (
      <polygon
        points={`${cx},${cy - r - 1} ${cx + r + 1},${cy + r} ${cx - r - 1},${cy + r}`}
        fill={fill}
        stroke={stroke}
        strokeWidth="1.8"
      />
    );
  }
  if (shape === 'hollow') {
    return <circle cx={cx} cy={cy} r={r} fill="#ffffff" stroke={fill} strokeWidth="2" />;
  }
  return <circle cx={cx} cy={cy} r={r} fill={fill} stroke={stroke} strokeWidth="1.8" />;
}

export function LiveBenchmarkingPage({
  snapshot,
  focusDim,
  resolvedHw,
  onChangeProfile,
  selectedCycleIndex,
  trackBRuns = [],
  trackBOnline = false,
  trackBApiBase,
  onChangeFocusDim,
  onSelectCycle,
  onOpenArtifact,
  onOpenTrackB,
  onOpenWaveIntake,
}: LiveBenchmarkingPageProps) {
  const [expandedRoofline, setExpandedRoofline] = useState<Record<'decode' | 'ttft' | 'repo_factory', boolean>>({
    decode: false,
    ttft: false,
    repo_factory: false,
  });
  const [hovered, setHovered] = useState<DualTooltipState | null>(null);

  const activeProfile = resolvedHw.profile;
  const isBluezoneSm89 = activeProfile.id === 'bluezone-sm89';
  const campaign = activeContinuousCampaign(snapshot);
  const continuousRunLabel = campaign
    ? `${continuousCampaignStatus(campaign, false)} iter ${campaign.current_iteration}/${campaign.iterations_k}`
    : 'Start Continuous Run →';
  const kernelProfile = snapshot?.kernel_profile;
  const activeKernelProfile = kernelProfile &&
    (kernelProfile.provenance?.target_profile === activeProfile.id ||
      (!kernelProfile.provenance?.target_profile && isBluezoneSm89))
    ? kernelProfile : undefined;

  const repoBench = useMemo(() => computeRepoFactoryBenchmark(trackBRuns), [trackBRuns]);
  const bench = snapshot?.live_benchmark;
  const series = useMemo(() => bench?.series ?? [], [bench?.series]);
  const scorecard = bench?.latest_scorecard;
  const measuredSeries = useMemo(() => series.filter((pt) => pt.measured), [series]);
  const hasMeasured = measuredSeries.length > 0;

  const cdrWaves = snapshot?.cdr_waves;
  const sm89Waves = useMemo(
    () =>
      (cdrWaves?.waves ?? []).filter(
        (w) => w.target_profile.toLowerCase().includes('sm89') || w.model.toLowerCase().includes('granite'),
      ),
    [cdrWaves?.waves],
  );
  const useWavePlot = isBluezoneSm89;

  const activeScorecardPoint = useMemo(() => {
    if (selectedCycleIndex !== null && series[selectedCycleIndex]?.measured) {
      return series[selectedCycleIndex];
    }
    return measuredSeries.length > 0 ? measuredSeries[measuredSeries.length - 1] : null;
  }, [measuredSeries, selectedCycleIndex, series]);

  const dualGeom = useMemo(() => computeDualLogLogRoofline(series), [series]);
  const waveGeom = useMemo(
    () => computeWaveDualLogLogRoofline(sm89Waves, HARDWARE_MODEL_PROFILES['bluezone-sm89']),
    [sm89Waves],
  );

  // Spark stratum filtering
  const activeStratumFilter: RooflineStratum | null =
    focusDim === 'iq2_xs' || focusDim === 'mxfp4' || focusDim === 'smoke' || focusDim === 'other'
      ? focusDim
      : null;

  const visibleSparkPoints = useMemo(() => {
    if (!activeStratumFilter) return dualGeom.points;
    return dualGeom.points.filter((p) => p.stratum === activeStratumFilter);
  }, [activeStratumFilter, dualGeom.points]);

  const visibleSparkArrows = useMemo(() => {
    if (!activeStratumFilter) return dualGeom.matchedArrows;
    return dualGeom.matchedArrows.filter((a) => a.stratum === activeStratumFilter);
  }, [activeStratumFilter, dualGeom.matchedArrows]);

  const waveQuantFilter = focusDim === 'q4_k_m' || focusDim === 'q2_k' ? focusDim.toUpperCase() : null;
  const visibleWaveArrows = useMemo(() => {
    if (focusDim === 'smoke') return [];
    return waveGeom.matchedArrows.filter((arrow) => !waveQuantFilter || arrow.quantKey === waveQuantFilter);
  }, [focusDim, waveGeom.matchedArrows, waveQuantFilter]);
  const visibleWavePoints = useMemo(() => waveGeom.points.filter((point) => {
    if (waveQuantFilter) return point.quantKey === waveQuantFilter;
    if (focusDim === 'smoke') {
      return point.candidate.control || /smoke|ref(?:erence)?/i.test(point.quantKey);
    }
    return true;
  }), [focusDim, waveGeom.points, waveQuantFilter]);

  const pointByCycle = useMemo(() => {
    const m = new Map<number, DualRooflinePoint>();
    for (const p of dualGeom.points) m.set(p.point.cycle, p);
    return m;
  }, [dualGeom.points]);

  const latestSpark = visibleSparkPoints[visibleSparkPoints.length - 1] ?? null;
  const bestWavePoint = useMemo(() =>
    visibleWavePoints.reduce<WaveRooflinePoint | null>((best, point) =>
      point.candidate.eligible && (point.candidate.decode_tok_s ?? 0) > (best?.candidate.decode_tok_s ?? 0)
        ? point : best, null),
  [visibleWavePoints]);
  const isWaveStock = (node: WaveRooflinePoint) => visibleWaveArrows.some(({ from }) => from === node);
  const isWaveHighlight = (node: WaveRooflinePoint) =>
    node === bestWavePoint || node.isPareto ||
    (focusDim === 'smoke' && node.candidate.control) ||
    isWaveStock(node);
  const plottedWavePoints = [...visibleWavePoints].sort((a, b) =>
    Number(isWaveHighlight(a)) - Number(isWaveHighlight(b)) ||
    Number(a === bestWavePoint) - Number(b === bestWavePoint),
  );
  const sparkCallout = visibleSparkPoints.find((point) => point.isLatest) ?? visibleSparkPoints.at(-1);
  const isSparkHighlight = (node: DualRooflinePoint) =>
    node === sparkCallout || node.isPareto || node.isBaseline || selectedCycleIndex === node.seriesIndex;
  const plottedSparkPoints = [...visibleSparkPoints].sort((a, b) =>
    Number(isSparkHighlight(a)) - Number(isSparkHighlight(b)) || Number(a === sparkCallout) - Number(b === sparkCallout),
  );

  const paretoCount = useMemo(
    () =>
      useWavePlot
        ? visibleWavePoints.filter((p) => p.isPareto).length
        : dualGeom.points.filter((p) => p.isPareto).length,
    [dualGeom.points, useWavePlot, visibleWavePoints],
  );

  const toggleRooflineCalc = (key: 'decode' | 'ttft' | 'repo_factory') => {
    setExpandedRoofline((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const handleSparkHover = (evt: MouseEvent<SVGGElement>, pane: 'throughput' | 'ttft', node: DualRooflinePoint) => {
    const wrap = evt.currentTarget.closest('.ck-roofline-pane');
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const left = Math.min(Math.max(10, rect.width - 255), Math.max(10, evt.clientX - rect.left + 12));
    const top = Math.max(8, evt.clientY - rect.top - 42);
    setHovered({ mode: 'spark', pane, node, left, top });
  };

  const handleWaveHover = (evt: MouseEvent<SVGGElement>, pane: 'throughput' | 'ttft', node: WaveRooflinePoint) => {
    const wrap = evt.currentTarget.closest('.ck-roofline-pane');
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const left = Math.min(Math.max(10, rect.width - 265), Math.max(10, evt.clientX - rect.left + 12));
    const top = Math.max(8, evt.clientY - rect.top - 42);
    setHovered({ mode: 'wave', pane, node, left, top });
  };

  // Active metrics for top cards & 4-gate promotion strip (100% data-driven from activeProfile!)
  const activeDual = activeScorecardPoint ? pointByCycle.get(activeScorecardPoint.cycle) ?? latestSpark : latestSpark;
  const decodeDim = activeScorecardPoint?.dimensions.decode ?? scorecard?.dimensions.decode;
  const ttftDim = activeScorecardPoint?.dimensions.ttft ?? scorecard?.dimensions.ttft;
  const memDim = activeScorecardPoint?.dimensions.mem ?? scorecard?.dimensions.mem;
  const qualDim = activeScorecardPoint?.dimensions.quality ?? scorecard?.dimensions.quality;
  const activeSparkArrow =
    (activeDual && dualGeom.matchedArrows.find((a) => a.stratum === activeDual.stratum)) ??
    dualGeom.matchedArrows[0] ??
    null;

  // Derived display values switching cleanly between bluezone-sm89 (Granite) & spark-gb10 (MiMo)
  const primaryDecodeDisplay = useWavePlot
    ? bestWavePoint?.candidate.decode_tok_s !== null && bestWavePoint?.candidate.decode_tok_s !== undefined
      ? `${bestWavePoint.candidate.decode_tok_s.toFixed(1)} tok/s`
      : '—'
    : decodeDim?.measured
      ? decodeDim.raw_display
      : '—';
  const primaryDecodeRatioText = useWavePlot
    ? bestWavePoint
      ? `${bestWavePoint.decodeNormThr.toFixed(2)}× ${bestWavePoint.quantKey} roof`
      : 'awaiting wave'
    : activeDual
      ? `${activeDual.decodeNormThr.toFixed(2)}× ceiling`
      : 'pending';
  const primaryDecodeBarPct = useWavePlot
    ? bestWavePoint
      ? Math.min(100, bestWavePoint.decodeNormThr * 100)
      : 0
    : decodeDim?.measured && decodeDim.pct !== null
      ? decodeDim.pct
      : 0;

  const primaryTtftDisplay = useWavePlot
    ? bestWavePoint?.candidate.ttft_ms !== null && bestWavePoint?.candidate.ttft_ms !== undefined
      ? `${bestWavePoint.candidate.ttft_ms.toFixed(1)} ms`
      : '—'
    : ttftDim?.measured
      ? ttftDim.raw_display
      : '—';
  const primaryTtftFloorRatioText = useWavePlot
    ? bestWavePoint
      ? `${bestWavePoint.ttftNormLatency.toFixed(2)}× floor ↓`
      : 'awaiting wave'
    : activeDual
      ? `${activeDual.ttftNormLatency.toFixed(1)}× floor ↓`
      : 'pending';
  const primaryTtftBarPct = useWavePlot
    ? bestWavePoint
      ? Math.min(100, (1 / Math.max(1, bestWavePoint.ttftNormLatency)) * 100)
      : 0
    : ttftDim?.measured && ttftDim.pct !== null
      ? ttftDim.pct
      : 0;

  const gate3Candidate = bestWavePoint?.candidate;
  const gate3Memory = gate3Candidate?.vram_peak_mib ?? null;
  const gate3Ttft = gate3Candidate?.ttft_ms ?? null;
  const gate3OverCap = gate3Memory !== null && gate3Memory > activeProfile.memoryCapValue;
  const gate3Verdict = useWavePlot
    ? gate3OverCap ? 'FAIL' : gate3Memory !== null && gate3Ttft !== null && gate3Ttft > 0 ? 'PASS' : 'UNMEASURED'
    : !memDim?.measured ? 'UNMEASURED' : memDim.guard_failed ? 'FAIL' : 'PASS';

  const { width, height, plotLeft, plotRight, plotTop, plotBottom } = DUAL_ROOFLINE_BOUNDS;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-live-benchmarking">
      {/* Data-Driven Hardware & Model Profile Selector Bar (Issue #250 — Zero Hardcoded Fallback) */}
      <div className="ck-guard-strip" data-testid="hardware-profile-bar">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <strong style={{ fontSize: 10.8, letterSpacing: '0.03em', color: '#0f172a', textTransform: 'uppercase' }}>
            Active Hardware &amp; Model Profile:
          </strong>
          {(['bluezone-sm89', 'spark-gb10'] as const).map((pid) => {
            const prof = HARDWARE_MODEL_PROFILES[pid];
            const isActive = activeProfile.id === pid;
            const hasData = pid === 'bluezone-sm89' ? resolvedHw.hasBluezoneWaves : resolvedHw.hasSparkSeries;
            return (
              <button
                key={pid}
                type="button"
                className={`ck-sub-btn ${isActive ? 'on-l1' : ''}`}
                style={{ fontSize: 10.8, padding: '3px 10px' }}
                onClick={() => onChangeProfile(pid)}
                aria-pressed={isActive}
                data-testid={`factory-runs-benchmark-profile-${pid}`}
              >
                {prof.shortName} · {pid === 'bluezone-sm89' ? 'Granite-4.0-H-Tiny' : 'MiMo'}
                {hasData ? ' ●' : ''}
              </button>
            );
          })}
          <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 9.8 }}>
            Source: {resolvedHw.detectedFrom}
          </span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span className="ck-mono" style={{ fontSize: 10.4, color: '#334155' }}>
            {activeProfile.bandwidthUnitNote} · {activeProfile.memoryGuardLabel}
          </span>
          {onOpenWaveIntake && (
            <button
              type="button"
              className="ck-btn ck-btn-l2"
              style={{ padding: '3px 10px', fontSize: 10.5 }}
              onClick={onOpenWaveIntake}
              data-testid="factory-runs-benchmark-continuous-run"
            >
              {continuousRunLabel}
            </button>
          )}
        </div>
      </div>

      {/* Top 3 Independent Metric Cards (No Single Composite Score Hiding Tradeoffs) */}
      <div className="ck-kpi-grid-3" data-testid="benchmark-scorecards">
        {/* 1. Primary Objective: Useful Decode Throughput */}
        <div
          className="ck-kpi-card"
          style={{
            borderTop: '3px solid #b91c1c',
            ...(focusDim === 'decode' ? { boxShadow: '0 0 0 2px #b91c1c35', background: '#fef2f2' } : {}),
          }}
          data-testid="scorecard-decode"
        >
          <button
            type="button"
            className="ck-scorecard-focus"
            aria-pressed={focusDim === 'decode'}
            onClick={() => onChangeFocusDim(focusDim === 'decode' ? 'all' : 'decode')}
            data-testid="factory-runs-scorecard-focus-decode"
          >
            <div className="ck-kpi-top">
              <span>1. PRIMARY OBJECTIVE · USEFUL DECODE</span>
              <span className="ck-mono" style={{ color: '#b91c1c', fontWeight: 750 }}>
                {primaryDecodeRatioText}
              </span>
            </div>
            <div className="ck-kpi-val" style={{ fontSize: 21, color: '#991b1b' }}>
              {primaryDecodeDisplay}{' '}
              <span style={{ fontSize: 11.5, fontWeight: 650, color: '#64748b' }}>
                {useWavePlot && bestWavePoint?.candidate.speedup_x
                  ? `(${bestWavePoint.candidate.speedup_x.toFixed(3)}× vs stock)`
                  : '(R ≤ min(P_ref/C, B_ref·J))'}
              </span>
            </div>
            <span className="ck-bar-track-full">
              <span className="ck-bar-fill" style={{ width: `${primaryDecodeBarPct}%`, background: '#b91c1c' }} />
            </span>
          </button>
          <div className="ck-roof-foot">
            <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
              {isBluezoneSm89
                ? 'bluezone-sm89 · Q4: 981–1,132 · Q2: 1,636–1,840 tok/s'
                : 'spark-gb10 · Ref ceiling 54.8 tok/s · Feasible below red roof'}
            </span>
            <button
              type="button"
              className={`ck-roof-toggle-btn ${expandedRoofline.decode ? 'open' : ''}`}
              onClick={(e) => {
                e.stopPropagation();
                toggleRooflineCalc('decode');
              }}
              data-testid="roofline-derive-decode"
            >
              {expandedRoofline.decode ? '▴ Hide' : '▾ Derive'}
            </button>
          </div>
        </div>

        {/* 2. Latency Lower Bound: Client TTFT */}
        <div
          className="ck-kpi-card"
          style={{
            borderTop: '3px solid #1d4ed8',
            ...(focusDim === 'ttft' ? { boxShadow: '0 0 0 2px #1d4ed835', background: '#eff6ff' } : {}),
          }}
          data-testid="scorecard-ttft"
        >
          <button
            type="button"
            className="ck-scorecard-focus"
            aria-pressed={focusDim === 'ttft'}
            onClick={() => onChangeFocusDim(focusDim === 'ttft' ? 'all' : 'ttft')}
            data-testid="factory-runs-scorecard-focus-ttft"
          >
            <div className="ck-kpi-top">
              <span>2. LATENCY LOWER BOUND · CLIENT TTFT</span>
              <span className="ck-mono" style={{ color: '#1d4ed8', fontWeight: 750 }}>
                {primaryTtftFloorRatioText}
              </span>
            </div>
            <div className="ck-kpi-val" style={{ fontSize: 21, color: '#1e40af' }}>
              {primaryTtftDisplay}{' '}
              <span style={{ fontSize: 11.5, fontWeight: 650, color: '#64748b' }}>
                (lower is better · floor {activeProfile.ttftFloorMs} ms)
              </span>
            </div>
            <span className="ck-bar-track-full">
              <span className="ck-bar-fill" style={{ width: `${primaryTtftBarPct}%`, background: '#1d4ed8' }} />
            </span>
          </button>
          <div className="ck-roof-foot">
            <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
              Right Log-Log Plot · T_TTFT ≥ max(F/P_ref, D/B_ref) · Feasible above blue
            </span>
            <button
              type="button"
              className={`ck-roof-toggle-btn ${expandedRoofline.ttft ? 'open' : ''}`}
              onClick={(e) => {
                e.stopPropagation();
                toggleRooflineCalc('ttft');
              }}
              data-testid="roofline-derive-ttft"
            >
              {expandedRoofline.ttft ? '▴ Hide' : '▾ Derive'}
            </button>
          </div>
        </div>

        {/* 3. Separate Hardware Ceiling: Track B Repo Factory (:18400 x86_64 DDR5) */}
        {(() => {
          const rf = repoBench.latest;
          const isRepoFocus = focusDim === 'repo_factory';
          const col = REPO_FACTORY_ROOFLINE_SPEC.color;
          return (
            <div
              className="ck-kpi-card"
              style={{
                borderTop: `3px solid ${col}`,
                ...(isRepoFocus ? { boxShadow: `0 0 0 2px ${col}40`, background: '#f0fdfa' } : {}),
              }}
              data-testid="scorecard-repo_factory"
            >
              <button
                type="button"
                className="ck-scorecard-focus"
                aria-pressed={isRepoFocus}
                onClick={() => onChangeFocusDim(isRepoFocus ? 'all' : 'repo_factory')}
                data-testid="factory-runs-scorecard-focus-repo-factory"
              >
                <div className="ck-kpi-top">
                  <span>3. TRACK B · REPO FACTORY (x86_64)</span>
                  <span className="ck-mono" style={{ color: !rf ? '#d97706' : '#0f766e', fontWeight: 750 }}>
                    {repoBench.activeRunning
                      ? '● running'
                      : rf
                        ? `${(rf.decodeTokS / REPO_FACTORY_ROOFLINE_TOK_S).toFixed(2)}× DDR5`
                        : trackBOnline
                          ? 'no runs'
                          : ':18400 offline'}
                  </span>
                </div>
                <div className="ck-kpi-val" style={{ fontSize: 21, color: col }}>
                  {rf ? `${rf.decodeTokS.toFixed(1)} tok/s` : '—'}{' '}
                  <span style={{ fontSize: 11.5, fontWeight: 650, color: '#64748b' }}>
                    ({rf?.ttftMs !== null && rf?.ttftMs !== undefined ? `${rf.ttftMs.toFixed(0)} ms TTFT` : 'Awaiting Track B'})
                  </span>
                </div>
                <span className="ck-bar-track-full">
                  <span
                    className="ck-bar-fill"
                    style={{
                      width: `${rf ? rf.pct : 0}%`,
                      background: rf && !rf.guardPassed ? '#dc2626' : col,
                    }}
                  />
                </span>
              </button>
              <div className="ck-roof-foot">
                <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
                  Separate x86 CPU DDR5 ceiling ({REPO_FACTORY_ROOFLINE_TOK_S.toFixed(1)} tok/s · never GPU fallback)
                </span>
                <button
                  type="button"
                  className={`ck-roof-toggle-btn ${expandedRoofline.repo_factory ? 'open' : ''}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleRooflineCalc('repo_factory');
                  }}
                  data-testid="roofline-derive-repo_factory"
                >
                  {expandedRoofline.repo_factory ? '▴ Hide' : '▾ Derive'}
                </button>
              </div>
            </div>
          );
        })()}
      </div>

      {/* 4 Independent Promotion Gates (Data-Driven by Active Hardware Profile) */}
      <div className="ck-gates-grid" data-testid="promotion-gates-strip">
        <div
          className={`ck-gate-box ${
            useWavePlot
              ? bestWavePoint?.candidate.eligible
                ? 'is-pass'
                : 'is-fail'
              : !activeScorecardPoint?.measured
                ? 'is-inconclusive'
                : activeScorecardPoint.guard_passed
                  ? 'is-pass'
                  : 'is-fail'
          }`}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 1 · Correctness</span>
            <span className="ck-mono" style={{ color: '#166534' }}>
              {useWavePlot
                ? bestWavePoint?.candidate.parity === false
                  ? 'FAIL ✗'
                  : 'PASS ✓'
                : !activeScorecardPoint?.measured
                  ? 'PENDING'
                  : activeScorecardPoint.guard_passed
                    ? 'PASS ✓'
                    : 'FAIL ✗'}
            </span>
          </div>
          <span style={{ color: '#475569' }}>Stage 1 activation, greedy parity, zero NaN/crash</span>
        </div>

        <div
          className={`ck-gate-box ${
            (useWavePlot ? bestWavePoint?.candidate.speedup_x : activeSparkArrow?.decodeSpeedupRatio) &&
            (useWavePlot ? bestWavePoint!.candidate.speedup_x! : activeSparkArrow!.decodeSpeedupRatio!) >= 1.05
              ? 'is-pass'
              : 'is-inconclusive'
          }`}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 2 · Performance</span>
            <span className="ck-mono" style={{ color: '#0f172a' }}>
              {useWavePlot
                ? bestWavePoint?.candidate.speedup_x
                  ? `${bestWavePoint.candidate.speedup_x.toFixed(3)}× vs stock`
                  : 'PENDING'
                : activeSparkArrow?.decodeSpeedupRatio
                  ? `${activeSparkArrow.decodeSpeedupRatio.toFixed(2)}× vs base`
                  : 'NEED PAIR'}
            </span>
          </div>
          <span style={{ color: '#475569' }}>Useful-decode 95% CI &gt; 1.05×; no stratum drop &gt; 5%</span>
        </div>

        <div
          className={`ck-gate-box ${gate3Verdict === 'PASS' ? 'is-pass' : gate3Verdict === 'FAIL' ? 'is-fail' : 'is-inconclusive'}`}
          data-testid="factory-runs-latency-memory-gate"
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 3 · Latency &amp; Memory</span>
            <span className="ck-mono">{gate3Verdict === 'PASS' ? 'PASS ✓' : gate3Verdict}</span>
          </div>
          <span style={{ color: '#475569' }}>
            {useWavePlot
              ? `${gate3Ttft === null ? 'TTFT unmeasured' : `${gate3Ttft.toFixed(1)} ms TTFT`} · ${gate3Memory === null ? 'VRAM unmeasured' : `${gate3Memory.toLocaleString()} MiB peak`}`
              : memDim?.measured ? memDim.raw_display : 'Memory unmeasured'}
          </span>
          <span style={{ color: '#475569' }}>{activeProfile.memoryGuardLabel}</span>
        </div>

        <div
          className={`ck-gate-box ${
            useWavePlot
              ? bestWavePoint?.candidate.parity === true
                ? 'is-pass'
                : 'is-inconclusive'
              : !qualDim?.measured
                ? 'is-inconclusive'
                : qualDim.guard_failed
                  ? 'is-fail'
                  : 'is-pass'
          }`}
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', fontWeight: 800, color: '#0f172a' }}>
            <span>Gate 4 · Quality &amp; Pareto</span>
            <span className="ck-mono" style={{ color: '#92400e' }}>
              {useWavePlot
                ? `${bestWavePoint?.candidate.parity === true ? 'PARITY PASS' : 'CHECK'} · ${paretoCount} Pareto`
                : `${qualDim?.measured ? qualDim.raw_display : 'INCONCLUSIVE'} · ${paretoCount} Pareto`}
            </span>
          </div>
          <span style={{ color: '#475569' }}>Independent non-inferiority ≤ 1 pt; keep Pareto frontier</span>
        </div>
      </div>

      {/* Expandable Roofline Derivation Panels (Data-Driven by Active Hardware Profile!) */}
      {expandedRoofline.repo_factory && (
        <div
          className="ck-roof-panel"
          style={{ borderLeft: `4px solid ${REPO_FACTORY_ROOFLINE_SPEC.color}` }}
          data-testid="roofline-panel-repo_factory"
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span
                className="ck-pill"
                style={{
                  background: REPO_FACTORY_ROOFLINE_SPEC.soft,
                  color: REPO_FACTORY_ROOFLINE_SPEC.color,
                  borderColor: REPO_FACTORY_ROOFLINE_SPEC.border,
                }}
              >
                TRACK B · x86 DDR5
              </span>
              <strong style={{ fontSize: 13, color: '#0f172a' }}>{REPO_FACTORY_ROOFLINE_SPEC.shortTitle}</strong>
            </div>
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              {onOpenTrackB && (
                <button type="button" className="ck-src-btn ck-src-btn-l2" onClick={onOpenTrackB}>
                  <span>Open Track B Tab →</span>
                </button>
              )}
              <button type="button" className="ck-roof-toggle-btn open" onClick={() => toggleRooflineCalc('repo_factory')}>
                ✕ Collapse
              </button>
            </div>
          </div>
          <div className="ck-roof-panel-grid" style={{ marginTop: 8 }}>
            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>1. Physical Inputs (x86 Host)</span>
                <span className="ck-mono">{repoBench.latest?.hostname ?? 'tpcbluezone2'}</span>
              </div>
              {REPO_FACTORY_ROOFLINE_SPEC.inputs.map(([k, v]) => (
                <div key={k} className="ck-kv-row" style={{ padding: '4px 0', fontSize: 11 }}>
                  <span style={{ color: '#64748b' }}>{k}</span>
                  <span className="ck-mono" style={{ fontWeight: 700, textAlign: 'right' }}>{v}</span>
                </div>
              ))}
            </div>
            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>2. Step-by-Step Roofline Arithmetic</span>
              </div>
              <div className="ck-roof-formula">{REPO_FACTORY_ROOFLINE_SPEC.formula}</div>
            </div>
            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>3. Live Track B Substitution</span>
                <span className="ck-mono">{repoBench.latest?.runId ?? 'Standby'}</span>
              </div>
              <div style={{ fontSize: 11.2, color: '#334155', lineHeight: 1.55 }}>
                {repoBench.latest ? (
                  <>
                    <div>
                      <strong>Observed:</strong>{' '}
                      <span className="ck-mono">
                        {repoBench.latest.decodeTokS.toFixed(2)} tok/s ÷ {REPO_FACTORY_ROOFLINE_TOK_S.toFixed(1)} ={' '}
                        {repoBench.latest.pct.toFixed(1)}%
                      </span>
                    </div>
                    <div style={{ marginTop: 4 }}>
                      TTFT <span className="ck-mono">{repoBench.latest.ttftMs ?? 'N/A'} ms</span> · KV-Cartridge{' '}
                      <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                        {repoBench.latest.cartridgeSpeedup !== null ? `${repoBench.latest.cartridgeSpeedup.toFixed(2)}×` : 'N/A'}
                      </span>{' '}
                      · Peak RSS <span className="ck-mono">{repoBench.latest.peakRssGib ?? 'N/A'} GiB</span>
                    </div>
                  </>
                ) : (
                  <div>No completed Track B run on {trackBApiBase ?? ':18400'} yet.</div>
                )}
              </div>
            </div>
          </div>
        </div>
      )}

      {CORE_DERIVE_DIMS.filter((k) => expandedRoofline[k]).map((dimKey) => {
        const spec = activeProfile.derivations[dimKey];
        const dim = activeScorecardPoint?.dimensions[dimKey] ?? scorecard?.dimensions[dimKey];
        const sub = formatRooflineSubstitution(dimKey, dim, activeScorecardPoint);
        return (
          <div
            key={`derive-${dimKey}`}
            className="ck-roof-panel"
            style={{ borderLeft: `4px solid ${dimKey === 'decode' ? '#b91c1c' : '#1d4ed8'}` }}
            data-testid={`roofline-panel-${dimKey}`}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span className="ck-pill" style={{ background: spec.soft, color: spec.color, borderColor: spec.border }}>
                  {spec.label}
                </span>
                <strong style={{ fontSize: 13, color: '#0f172a' }}>{spec.shortTitle}</strong>
              </div>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <button
                  type="button"
                  className="ck-src-btn"
                  onClick={() => onOpenArtifact('intent_spec', activeScorecardPoint ?? undefined)}
                >
                  <FileText size={10} aria-hidden />
                  <span>target-spec.md</span>
                </button>
                <button type="button" className="ck-roof-toggle-btn open" onClick={() => toggleRooflineCalc(dimKey)}>
                  ✕ Collapse
                </button>
              </div>
            </div>
            <div className="ck-roof-panel-grid" style={{ marginTop: 8 }}>
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>1. Physical Reference Inputs ({activeProfile.shortName})</span>
                </div>
                {spec.inputs.map(([lbl, val]) => (
                  <div key={lbl} className="ck-kv-row" style={{ padding: '4px 0', fontSize: 10.8 }}>
                    <span style={{ color: '#475569' }}>{lbl}</span>
                    <span className="ck-mono" style={{ fontWeight: 650, textAlign: 'right' }}>{val}</span>
                  </div>
                ))}
              </div>
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>2. Reference Boundary Derivation</span>
                </div>
                <div className="ck-roof-formula">{spec.formulaBlock}</div>
              </div>
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>3. Live Substitution ({useWavePlot ? bestWavePoint?.waveLabel ?? 'Wave' : activeScorecardPoint?.generation_label ?? 'Standby'})</span>
                </div>
                {useWavePlot && bestWavePoint ? (
                  <div className="ck-mono" style={{ fontSize: 10.6, fontWeight: 700, color: spec.color }}>
                    {dimKey === 'decode'
                      ? `${bestWavePoint.candidate.id}: ${bestWavePoint.candidate.decode_tok_s?.toFixed(1)} tok/s ÷ ${bestWavePoint.ceilingTokS} tok/s (${bestWavePoint.quantKey}) = ${(bestWavePoint.decodeNormThr * 100).toFixed(1)}% · Implied BW ≈ ${bestWavePoint.impliedBandwidthGBs} / 736 GB/s`
                      : `${bestWavePoint.candidate.id}: ${bestWavePoint.candidate.ttft_ms?.toFixed(1) ?? '—'} ms ÷ ${activeProfile.ttftFloorMs} ms floor = ${bestWavePoint.ttftNormLatency.toFixed(2)}×`}
                  </div>
                ) : (
                  <div className="ck-mono" style={{ fontSize: 10.6, fontWeight: 700, color: spec.color }}>
                    {sub.scoreRule}
                  </div>
                )}
                <div className="ck-roof-qa" style={{ marginTop: 8 }}>
                  <strong>{spec.qaTitle}</strong>
                  <br />
                  {spec.qaAnswer}
                </div>
              </div>
            </div>
          </div>
        );
      })}

      {/* FIGURE 1: SIDE-BY-SIDE LOG-LOG ROOFLINE COORDINATES (Throughput /--- & TTFT \___) */}
      <div className="ck-card" style={{ padding: '14px 16px' }} data-testid="live-roofline-chart-card">
        <div className="ck-card-title" style={{ marginBottom: 6, flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span>
              Roofline Coordinates — {activeProfile.shortName} · {activeProfile.modelLabel.split(' ')[0]} (Log-Log Axes)
            </span>
            <span
              className={`ck-pill ${
                activeKernelProfile ||
                (useWavePlot ? waveGeom.points : dualGeom.points).some((point) => point.decodeIntensitySource === 'measured')
                  ? 'ck-pill-l2'
                  : 'ck-pill-amber'
              } ck-mono`}
              style={{ fontSize: 9.5 }}
              data-testid="factory-runs-roofline-calibration"
            >
              {activeKernelProfile
                ? `Profile measured · ${activeKernelProfile.profiler_tier}`
                : (useWavePlot ? waveGeom.points : dualGeom.points).some((point) => point.decodeIntensitySource === 'measured')
                  ? 'Decode I / I* · measured where marked · TTFT modeled'
                  : 'Calibration pending'}
            </span>
            <span className="ck-pill ck-pill-l2" style={{ fontSize: 9.5 }}>
              {useWavePlot
                ? `Y: Measured (${sm89Waves.length} C×D×R waves)`
                : bench?.source === 'lab_measurement_index'
                  ? 'Y: Measured (:19220/v1/measurements)'
                  : hasMeasured
                    ? 'Y: Measured (Lab report.json)'
                    : 'Pending Lab Seam'}
            </span>
          </div>

          <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap', fontSize: 10.6 }}>
            <button
              type="button"
              className="ck-src-btn ck-src-btn-l2"
              style={{ padding: '4px 8px' }}
              onClick={() => onOpenArtifact('lab_report', activeScorecardPoint ?? undefined)}
            >
              <FileText size={11} aria-hidden />
              <span>report.json</span>
            </button>
          </div>
        </div>

        <div style={{ fontSize: 11, color: '#64748b', marginBottom: 10 }}>
          Throughput rises along the bandwidth slope and saturates at the precision-specific compute ceiling; TTFT latency
          lower bound falls and saturates at the compute-time floor. Arrows connect{' '}
          <strong>matched-stratum stock baseline → best candidate</strong> only.
        </div>

        {/* Side-by-Side Pair of Log-Log SVGs */}
        <div className="ck-roofline-pair-grid" data-testid="dual-loglog-roofline-grid">
          {/* LEFT PANE: Throughput: Roofline (Red /---) */}
          <div className="ck-roofline-pane" style={{ position: 'relative' }} data-testid="throughput-roofline-pane">
            <div className="ck-roofline-pane-title">
              <span style={{ color: '#991b1b' }}>Throughput: Roofline</span>
              <span className="ck-mono" style={{ fontSize: 10, color: '#64748b', fontWeight: 650 }}>
                R ≤ min(P_ref/C, B_ref·J) · higher is better
              </span>
            </div>

            {hovered && hovered.pane === 'throughput' && (
              <div className="ck-chart-tooltip" style={{ left: hovered.left, top: hovered.top }} data-testid="benchmark-chart-tooltip">
                {hovered.mode === 'wave' ? (
                  <>
                    <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4, gap: 8 }}>
                      <strong>{hovered.node.candidate.id}</strong>
                      <span className="ck-mono" style={{ color: '#fca5a5', fontWeight: 800 }}>
                        {hovered.node.candidate.decode_tok_s?.toFixed(1)} tok/s
                      </span>
                    </div>
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '2px 10px', fontSize: 10.5, color: '#cbd5e1' }}>
                      <span>Quant / Ceiling:</span>
                      <span className="ck-mono">{hovered.node.quantKey} ({hovered.node.ceilingTokS} tok/s)</span>
                      <span>X Speedup vs Stock:</span>
                      <span className="ck-mono" style={{ color: '#34d399', fontWeight: 700 }}>
                        {hovered.node.candidate.speedup_x ? `${hovered.node.candidate.speedup_x.toFixed(3)}×` : '—'}
                      </span>
                      <span>Decode I / I* ({hovered.node.decodeIntensitySource})</span>
                      <span className="ck-mono">{hovered.node.decodeNormI.toPrecision(3)}</span>
                      {hovered.node.candidate.kernel_profile && (
                        <>
                          <span>Kernel evidence</span>
                          <span className="ck-mono">{hovered.node.candidate.kernel_profile.status}</span>
                          <span>Hardware counters</span>
                          <span className="ck-mono">{hovered.node.candidate.kernel_profile.counters}</span>
                          {hovered.node.candidate.kernel_profile.achieved_bw_gb_s != null && (
                            <>
                              <span>Measured DRAM BW</span>
                              <span className="ck-mono">{hovered.node.candidate.kernel_profile.achieved_bw_gb_s?.toFixed(1)} GB/s</span>
                            </>
                          )}
                        </>
                      )}
                      <span>Implied BW (est.):</span>
                      <span className="ck-mono" style={{ color: '#fcd34d' }}>
                        {hovered.node.impliedBandwidthGBs} / {activeProfile.peakBandwidthGBs} GB/s
                      </span>
                      <span>Peak VRAM:</span>
                      <span className="ck-mono">
                        {hovered.node.candidate.vram_peak_mib !== null
                          ? `${hovered.node.candidate.vram_peak_mib.toLocaleString()} MiB`
                          : 'N/A'}
                      </span>
                    </div>
                  </>
                ) : (
                  <>
                    <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4, gap: 8 }}>
                      <strong>
                        {hovered.node.point.generation_label} · {ROOFLINE_STRATUM_META[hovered.node.stratum].label}
                      </strong>
                      <span className="ck-mono" style={{ color: '#fca5a5', fontWeight: 800 }}>
                        {hovered.node.decodeRawDisplay}
                      </span>
                    </div>
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '2px 10px', fontSize: 10.5, color: '#cbd5e1' }}>
                      <span>Norm. Throughput:</span>
                      <span className="ck-mono">{hovered.node.decodeNormThr.toFixed(3)}× ceiling</span>
                      <span>Decode I / I* ({hovered.node.decodeIntensitySource})</span>
                      <span className="ck-mono" style={{ color: '#fcd34d' }}>{hovered.node.decodeNormI.toPrecision(3)}</span>
                      <span>Peak Mem (cgroup):</span>
                      <span className="ck-mono">
                        {hovered.node.peakMemGib !== null ? `${hovered.node.peakMemGib.toFixed(1)} GiB` : 'N/A'}
                      </span>
                    </div>
                  </>
                )}
              </div>
            )}

            <svg viewBox={`0 0 ${width} ${height}`} width="100%" xmlns="http://www.w3.org/2000/svg" data-testid="throughput-roofline-svg">
              <rect data-roofline-plot x={plotLeft} y={plotTop} width={plotRight - plotLeft} height={plotBottom - plotTop} fill="none" />

              <defs>
                <marker id="ck-arr-thr" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#0f172a" />
                </marker>
              </defs>

              <path d={dualGeom.thrFeasibleFill} fill="rgba(185, 28, 28, 0.065)" />

              {LOG_Y_THR_TICKS.map((t) => {
                const y = dualLogYThroughput(t.val);
                return (
                  <g key={`ty-${t.val}`}>
                    <line
                      x1={plotLeft}
                      y1={y}
                      x2={plotRight}
                      y2={y}
                      stroke={t.val === 0.01 ? '#94a3b8' : t.major ? '#cbd5e1' : '#f1f5f9'}
                      strokeWidth={t.val === 0.01 ? 1.4 : t.major ? 1.1 : 0.9}
                    />
                    {t.label && (
                      <text
                        x={plotLeft - 8}
                        y={y + 3.5}
                        textAnchor="end"
                        fill={t.major ? '#334155' : '#94a3b8'}
                        fontSize={t.major ? '10' : '8.8'}
                        fontWeight={t.major ? 750 : 600}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              {LOG_X_TICKS.map((t) => {
                const x = dualLogX(t.val);
                const isRidge = t.val === 1;
                return (
                  <g key={`tx-${t.val}`}>
                    <line
                      x1={x}
                      y1={plotTop}
                      x2={x}
                      y2={plotBottom}
                      stroke={t.val === 0.01 ? '#94a3b8' : isRidge ? '#cbd5e1' : t.major ? '#e2e8f0' : '#f1f5f9'}
                      strokeWidth={t.val === 0.01 ? 1.4 : isRidge ? 1.4 : t.major ? 1 : 0.8}
                      strokeDasharray={isRidge ? '4,4' : undefined}
                    />
                    {t.label && (
                      <text
                        x={x}
                        y={plotBottom + 16}
                        textAnchor="middle"
                        fill={isRidge ? '#0f172a' : '#475569'}
                        fontSize="10"
                        fontWeight={isRidge ? 800 : 700}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              <text x={(plotLeft + plotRight) / 2} y={plotBottom + 38} textAnchor="middle" fill="#0f172a" fontSize="10.8" fontWeight="750">
                Normalized arithmetic intensity, I / I* (log₁₀)
              </text>
              <text x="16" y={(plotTop + plotBottom) / 2} textAnchor="middle" fill="#0f172a" fontSize="10.8" fontWeight="750" transform={`rotate(-90 16 ${(plotTop + plotBottom) / 2})`}>
                Normalized throughput (log₁₀ · % ceiling)
              </text>

              <path d={dualGeom.thrRoofPath} fill="none" stroke="#b91c1c" strokeWidth="3" strokeLinejoin="round" data-testid="throughput-roofline-envelope" />

              <text x={dualLogX(0.032)} y={dualLogYThroughput(0.16)} fill="#991b1b" fontSize="9.8" fontWeight="750">
                Bandwidth-limited
              </text>
              <text x={dualLogX(3.2)} y={plotTop - 10} textAnchor="middle" fill="#991b1b" fontSize="10" fontWeight="800">
                Compute ceiling (100%)
              </text>
              <text x={dualLogX(3.2)} y={dualLogYThroughput(0.11)} textAnchor="middle" fill="#64748b" fontSize="9.8" fontWeight="650">
                Feasible results
              </text>
              <text x={dualLogX(3.2)} y={dualLogYThroughput(0.11) + 13} textAnchor="middle" fill="#64748b" fontSize="9.8" fontWeight="650">
                lie below the curve
              </text>

              {useWavePlot ? (
                <>
                  {visibleWaveArrows.map((arr) => (
                    <line
                      key={`wt-arr-${arr.quantKey}`}
                      x1={arr.from.decodeX}
                      y1={arr.from.decodeY}
                      x2={arr.to.decodeX}
                      y2={arr.to.decodeY}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-thr)"
                      opacity="0.82"
                      data-testid={`thr-matched-arrow-${arr.quantKey}`}
                    />
                  ))}
                  {plottedWavePoints.map((node, i) => {
                    const highlighted = isWaveHighlight(node);
                    const r = node === bestWavePoint ? 6.2 : highlighted ? 4.5 : 3;
                    const shape = node.quantKey.includes('Q2') ? 'circle' : 'square';
                    return (
                      <g
                        key={`wt-pt-${node.waveId}-${node.candidate.id}-${i}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        onMouseEnter={(e) => handleWaveHover(e, 'throughput', node)}
                        onMouseLeave={() => setHovered(null)}
                        data-testid={node === bestWavePoint ? 'thr-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.decodeX} cy={node.decodeY} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          shape,
                          node.decodeX,
                          node.decodeY,
                          r,
                          node.candidate.eligible ? node.color : '#dc2626',
                          isWaveStock(node) ? '#0f172a' : '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              ) : (
                <>
                  {visibleSparkArrows.map((arr) => (
                    <line
                      key={`t-arr-${arr.stratum}`}
                      x1={arr.from.decodeX}
                      y1={arr.from.decodeY}
                      x2={arr.to.decodeX}
                      y2={arr.to.decodeY}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-thr)"
                      opacity="0.78"
                      data-testid={`thr-matched-arrow-${arr.stratum}`}
                    />
                  ))}
                  {plottedSparkPoints.map((node) => {
                    const meta = ROOFLINE_STRATUM_META[node.stratum];
                    const isSelected = selectedCycleIndex === node.seriesIndex;
                    const highlighted = isSparkHighlight(node);
                    const r = node === sparkCallout || isSelected ? 6.2 : highlighted ? 4.5 : 3;
                    return (
                      <g
                        key={`t-pt-${node.point.cycle}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        onMouseEnter={(e) => handleSparkHover(e, 'throughput', node)}
                        onMouseLeave={() => setHovered(null)}
                        onClick={() => onSelectCycle(node.seriesIndex)}
                        data-testid={node.isLatest ? 'thr-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.decodeX} cy={node.decodeY} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          meta.shape,
                          node.decodeX,
                          node.decodeY,
                          r,
                          node.gateVerdict === 'FAIL' ? '#dc2626' : meta.color,
                          '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              )}
              {useWavePlot
                ? bestWavePoint && (
                    <RooflineCallout x={bestWavePoint.decodeX} y={bestWavePoint.decodeY}
                      label={`${bestWavePoint.candidate.decode_tok_s?.toFixed(1)} tok/s (${bestWavePoint.quantKey})`} markers={visibleWavePoints} />
                  )
                : sparkCallout && (
                    <RooflineCallout x={sparkCallout.decodeX} y={sparkCallout.decodeY}
                      label={`${sparkCallout.point.generation_label} (${sparkCallout.decodeRawDisplay})`} markers={visibleSparkPoints} />
                  )}
            </svg>
          </div>

          {/* RIGHT PANE: TTFT: latency lower bound (Blue \___) */}
          <div className="ck-roofline-pane" style={{ position: 'relative' }} data-testid="ttft-roofline-pane">
            <div className="ck-roofline-pane-title">
              <span style={{ color: '#1e40af' }}>TTFT: latency lower bound</span>
              <span className="ck-mono" style={{ fontSize: 10, color: '#64748b', fontWeight: 650 }}>
                T_TTFT ≥ max(F/P_ref, D/B_ref) · lower is better
              </span>
            </div>

            {hovered && hovered.pane === 'ttft' && (
              <div className="ck-chart-tooltip" style={{ left: hovered.left, top: hovered.top }} data-testid="benchmark-chart-tooltip">
                {hovered.mode === 'wave' ? (
                  <>
                    <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4, gap: 8 }}>
                      <strong>{hovered.node.candidate.id}</strong>
                      <span className="ck-mono" style={{ color: '#93c5fd', fontWeight: 800 }}>
                        {hovered.node.candidate.ttft_ms !== null ? `${hovered.node.candidate.ttft_ms.toFixed(1)} ms` : '—'}
                      </span>
                    </div>
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '2px 10px', fontSize: 10.5, color: '#cbd5e1' }}>
                      <span>Normalized TTFT:</span>
                      <span className="ck-mono">{hovered.node.ttftNormLatency.toFixed(2)}× floor</span>
                      <span>Modeled I / I* (est.):</span>
                      <span className="ck-mono" style={{ color: '#fcd34d' }}>{hovered.node.ttftNormI.toFixed(2)}</span>
                      <span>Peak VRAM:</span>
                      <span className="ck-mono">
                        {hovered.node.candidate.vram_peak_mib !== null
                          ? `${hovered.node.candidate.vram_peak_mib.toLocaleString()} MiB`
                          : 'N/A'}
                      </span>
                    </div>
                  </>
                ) : (
                  <>
                    <div style={{ display: 'flex', justifyContent: 'space-between', marginBottom: 4, gap: 8 }}>
                      <strong>
                        {hovered.node.point.generation_label} · {ROOFLINE_STRATUM_META[hovered.node.stratum].label}
                      </strong>
                      <span className="ck-mono" style={{ color: '#93c5fd', fontWeight: 800 }}>
                        {hovered.node.ttftRawDisplay}
                      </span>
                    </div>
                    <div style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '2px 10px', fontSize: 10.5, color: '#cbd5e1' }}>
                      <span>Normalized TTFT:</span>
                      <span className="ck-mono">{hovered.node.ttftNormLatency.toFixed(1)}× floor</span>
                      <span>Modeled I / I* (est.):</span>
                      <span className="ck-mono" style={{ color: '#fcd34d' }}>{hovered.node.ttftNormI.toFixed(2)}</span>
                      <span>Lower Bound at I*:</span>
                      <span className="ck-mono">{hovered.node.ttftLowerBound.toFixed(2)}× floor</span>
                    </div>
                  </>
                )}
              </div>
            )}

            <svg viewBox={`0 0 ${width} ${height}`} width="100%" xmlns="http://www.w3.org/2000/svg" data-testid="ttft-roofline-svg">
              <rect data-roofline-plot x={plotLeft} y={plotTop} width={plotRight - plotLeft} height={plotBottom - plotTop} fill="none" />

              <defs>
                <marker id="ck-arr-ttft" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                  <path d="M 0 1 L 10 5 L 0 9 z" fill="#0f172a" />
                </marker>
              </defs>

              <path d={dualGeom.ttftFeasibleFill} fill="rgba(29, 78, 216, 0.065)" />

              {LOG_Y_TTFT_TICKS.map((t) => {
                const y = dualLogYTtft(t.val);
                return (
                  <g key={`ly-${t.val}`}>
                    <line
                      x1={plotLeft}
                      y1={y}
                      x2={plotRight}
                      y2={y}
                      stroke={t.val === 1 ? '#94a3b8' : t.major ? '#cbd5e1' : '#f1f5f9'}
                      strokeWidth={t.val === 1 ? 1.4 : t.major ? 1.1 : 0.9}
                    />
                    {t.label && (
                      <text
                        x={plotLeft - 8}
                        y={y + 3.5}
                        textAnchor="end"
                        fill={t.major ? '#334155' : '#94a3b8'}
                        fontSize={t.major ? '10' : '8.8'}
                        fontWeight={t.major ? 750 : 600}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              {LOG_X_TICKS.map((t) => {
                const x = dualLogX(t.val);
                const isRidge = t.val === 1;
                return (
                  <g key={`lx-${t.val}`}>
                    <line
                      x1={x}
                      y1={plotTop}
                      x2={x}
                      y2={plotBottom}
                      stroke={t.val === 0.01 ? '#94a3b8' : isRidge ? '#cbd5e1' : t.major ? '#e2e8f0' : '#f1f5f9'}
                      strokeWidth={t.val === 0.01 ? 1.4 : isRidge ? 1.4 : t.major ? 1 : 0.8}
                      strokeDasharray={isRidge ? '4,4' : undefined}
                    />
                    {t.label && (
                      <text
                        x={x}
                        y={plotBottom + 16}
                        textAnchor="middle"
                        fill={isRidge ? '#0f172a' : '#475569'}
                        fontSize="10"
                        fontWeight={isRidge ? 800 : 700}
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {t.label}
                      </text>
                    )}
                  </g>
                );
              })}

              <text x={(plotLeft + plotRight) / 2} y={plotBottom + 38} textAnchor="middle" fill="#0f172a" fontSize="10.8" fontWeight="750">
                Normalized arithmetic intensity, I / I* (log₁₀, modeled est.)
              </text>
              <text x="16" y={(plotTop + plotBottom) / 2} textAnchor="middle" fill="#0f172a" fontSize="10.8" fontWeight="750" transform={`rotate(-90 16 ${(plotTop + plotBottom) / 2})`}>
                Normalized TTFT (log₁₀ · ×floor)
              </text>

              <path d={dualGeom.ttftFloorPath} fill="none" stroke="#1d4ed8" strokeWidth="3" strokeLinejoin="round" data-testid="ttft-lower-bound-envelope" />

              <text x={dualLogX(0.08)} y={plotTop + 16} fill="#1e40af" fontSize="9.8" fontWeight="750">
                Memory-transfer bound
              </text>
              <text x={dualLogX(3.2)} y={plotBottom - 7} textAnchor="middle" fill="#1e40af" fontSize="10" fontWeight="800">
                Compute-time floor (1× = {activeProfile.ttftFloorMs} ms)
              </text>
              <text x={dualLogX(3.2)} y={dualLogYTtft(14)} textAnchor="middle" fill="#64748b" fontSize="9.8" fontWeight="650">
                Feasible results
              </text>
              <text x={dualLogX(3.2)} y={dualLogYTtft(14) + 13} textAnchor="middle" fill="#64748b" fontSize="9.8" fontWeight="650">
                lie above the curve
              </text>

              {useWavePlot ? (
                <>
                  {visibleWaveArrows.filter(({ from, to }) => from.candidate.ttft_ms !== null && to.candidate.ttft_ms !== null).map((arr) => (
                    <line
                      key={`wl-arr-${arr.quantKey}`}
                      x1={arr.from.ttftX}
                      y1={arr.from.ttftY}
                      x2={arr.to.ttftX}
                      y2={arr.to.ttftY}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-ttft)"
                      opacity="0.82"
                      data-testid={`ttft-matched-arrow-${arr.quantKey}`}
                    />
                  ))}
                  {plottedWavePoints.filter((point) => point.candidate.ttft_ms !== null).map((node, i) => {
                    const highlighted = isWaveHighlight(node);
                    const r = node === bestWavePoint ? 6.2 : highlighted ? 4.5 : 3;
                    const shape = node.quantKey.includes('Q2') ? 'circle' : 'square';
                    return (
                      <g
                        key={`wl-pt-${node.waveId}-${node.candidate.id}-${i}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        onMouseEnter={(e) => handleWaveHover(e, 'ttft', node)}
                        onMouseLeave={() => setHovered(null)}
                        data-testid={node === bestWavePoint ? 'ttft-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.ttftX} cy={node.ttftY} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          shape,
                          node.ttftX,
                          node.ttftY,
                          r,
                          node.candidate.eligible ? node.color : '#dc2626',
                          isWaveStock(node) ? '#0f172a' : '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              ) : (
                <>
                  {visibleSparkArrows.map((arr) => (
                    <line
                      key={`l-arr-${arr.stratum}`}
                      x1={arr.from.ttftX}
                      y1={arr.from.ttftY}
                      x2={arr.to.ttftX}
                      y2={arr.to.ttftY}
                      stroke="#0f172a"
                      strokeWidth="1.8"
                      strokeDasharray="4,2.5"
                      markerEnd="url(#ck-arr-ttft)"
                      opacity="0.78"
                      data-testid={`ttft-matched-arrow-${arr.stratum}`}
                    />
                  ))}
                  {plottedSparkPoints.map((node) => {
                    const meta = ROOFLINE_STRATUM_META[node.stratum];
                    const isSelected = selectedCycleIndex === node.seriesIndex;
                    const highlighted = isSparkHighlight(node);
                    const r = node === sparkCallout || isSelected ? 6.2 : highlighted ? 4.5 : 3;
                    return (
                      <g
                        key={`l-pt-${node.point.cycle}`}
                        data-roofline-marker
                        opacity={highlighted ? 1 : 0.35}
                        style={{ cursor: 'pointer' }}
                        onMouseEnter={(e) => handleSparkHover(e, 'ttft', node)}
                        onMouseLeave={() => setHovered(null)}
                        onClick={() => onSelectCycle(node.seriesIndex)}
                        data-testid={node.isLatest ? 'ttft-latest-point' : undefined}
                      >
                        {node.isPareto && (
                          <circle cx={node.ttftX} cy={node.ttftY} r={r + 3.5} fill="none" stroke="#f59e0b" strokeWidth="1.8" />
                        )}
                        {renderStratumMarker(
                          meta.shape,
                          node.ttftX,
                          node.ttftY,
                          r,
                          node.gateVerdict === 'FAIL' ? '#dc2626' : meta.color,
                          '#ffffff',
                        )}
                      </g>
                    );
                  })}
                </>
              )}
              {useWavePlot
                ? bestWavePoint && bestWavePoint.candidate.ttft_ms !== null && (
                    <RooflineCallout x={bestWavePoint.ttftX} y={bestWavePoint.ttftY}
                      label={`${bestWavePoint.candidate.ttft_ms?.toFixed(1)} ms`} markers={visibleWavePoints} />
                  )
                : sparkCallout && (
                    <RooflineCallout x={sparkCallout.ttftX} y={sparkCallout.ttftY}
                      label={`${sparkCallout.point.generation_label} (${sparkCallout.ttftRawDisplay})`} markers={visibleSparkPoints} />
                  )}
            </svg>
          </div>
        </div>

        {/* Calibration Record & Honest Provenance Footer (Data-Driven by Active Hardware Profile) */}
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            flexWrap: 'wrap',
            gap: 8,
            marginTop: 10,
            paddingTop: 8,
            borderTop: '1px solid #e2e8f0',
            fontSize: 10.6,
            color: '#475569',
          }}
          data-testid="roofline-calibration-footer"
        >
          <span className="ck-mono">
            <strong>Ref Calibration ({activeProfile.hardwareLabel}):</strong> B_ref = {activeProfile.peakBandwidthGBs} GB/s ·
            T_floor = {activeProfile.ttftFloorMs} ms · Gold ring = ★ Pareto frontier
          </span>
          <span className="ck-mono" style={{ color: '#92400e' }}>
            Hover for decode I/I* source · TTFT modeled · Y = Measured Lab Reports
          </span>
        </div>
      </div>

      {activeKernelProfile && (
        <KernelProfileCard profile={activeKernelProfile} peakBandwidth={activeProfile.peakBandwidthGBs} />
      )}

      {/* Multi-Run Hill-Climb Trajectory View (Issue #258) */}
      {cdrWaves && cdrWaves.waves.length > 0 && (
        <HillClimbTrajectoryPanel
          waves={cdrWaves.waves}
          activeProfile={activeProfile}
          onStartContinuousRun={onOpenWaveIntake}
          continuousRunLabel={continuousRunLabel}
        />
      )}

      {/* C x D x R Combinatorial Wave Carryover & X-Factor Speedup Panel (Issue #250) */}
      <CdrWaveCarryoverPanel
        cdrWaves={cdrWaves}
        activeProfile={activeProfile}
        onJumpToIntake={onOpenWaveIntake ? () => onOpenWaveIntake() : undefined}
      />

      {/* Spark Lab Configuration Results & Pareto Ledger */}
      {series.length > 0 && (
        <div className="ck-card" data-testid="benchmark-ledger-table">
          <div className="ck-card-title">
            <span>Spark GB10 Lab Configuration Results &amp; Pareto Ledger (Click Any Row to Focus)</span>
            <span className="ck-pill ck-pill-muted ck-mono">
              {dualGeom.points.length} measured · {dualGeom.inFlightCount} in flight
            </span>
          </div>

          <div style={{ overflowX: 'auto' }}>
            <table className="ck-table">
              <thead>
                <tr>
                  <th>Configuration / Run</th>
                  <th>Stratum (Precision)</th>
                  <th>Useful Decode (tok/s · Norm R)</th>
                  <th>Client TTFT (ms · ×Floor)</th>
                  <th>Normalized I / I*</th>
                  <th>Peak Mem (cgroup)</th>
                  <th>4-Gate Verdict</th>
                  <th>Lab Report</th>
                </tr>
              </thead>
              <tbody>
                {[...series].reverse().map((item) => {
                  const seriesIdx = item.cycle - 1;
                  const dp = pointByCycle.get(item.cycle);
                  const stratumMeta = dp ? ROOFLINE_STRATUM_META[dp.stratum] : null;
                  const rowCls = dp?.isPareto ? 'winner-row' : dp?.gateVerdict === 'FAIL' ? 'blocked-row' : '';
                  return (
                    <tr
                      key={item.delivery_id ?? item.cycle}
                      className={rowCls}
                      style={{ cursor: 'pointer' }}
                      onClick={() => onSelectCycle(seriesIdx)}
                    >
                      <td>
                        <strong>{item.generation_label}</strong>{' '}
                        {dp?.isPareto && (
                          <span className="ck-pill ck-pill-amber" style={{ fontSize: 9, padding: '1px 5px', marginLeft: 3 }}>
                            ★ Pareto
                          </span>
                        )}{' '}
                        <span className="ck-mono" style={{ fontSize: 10, color: '#64748b' }}>
                          {item.task_id ?? item.tag}
                        </span>
                      </td>
                      <td>
                        {stratumMeta ? (
                          <span
                            className="ck-pill"
                            style={{
                              background: stratumMeta.soft,
                              color: stratumMeta.color,
                              borderColor: stratumMeta.border,
                              fontSize: 9.8,
                            }}
                          >
                            {stratumMeta.label}
                          </span>
                        ) : (
                          <span className="ck-pill ck-pill-muted">In Flight</span>
                        )}
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 700, color: '#991b1b' }}>
                        {dp ? `${dp.decodeRawDisplay} (${dp.decodeNormThr.toFixed(2)}×)` : 'In Flight'}
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 700, color: '#1e40af' }}>
                        {dp ? `${dp.ttftRawDisplay} (${dp.ttftNormLatency.toFixed(1)}×)` : 'In Flight'}
                      </td>
                      <td className="ck-mono" style={{ color: '#64748b', fontSize: 10.8 }}>
                        {dp ? `D ${dp.decodeNormI.toPrecision(3)} (${dp.decodeIntensitySource}) · T ${dp.ttftNormI.toFixed(2)} (est.)` : '—'}
                      </td>
                      <td
                        className="ck-mono"
                        style={{
                          color: item.dimensions.mem.guard_failed ? '#dc2626' : '#0f172a',
                          fontWeight: item.dimensions.mem.guard_failed ? 800 : 500,
                        }}
                      >
                        {item.dimensions.mem.measured ? item.dimensions.mem.raw_display : 'N/A'}
                      </td>
                      <td>
                        {dp ? (
                          <span
                            className={`ck-pill ${
                              dp.gateVerdict === 'PASS'
                                ? 'ck-pill-l2'
                                : dp.gateVerdict === 'FAIL'
                                  ? 'ck-pill-danger'
                                  : 'ck-pill-amber'
                            }`}
                            style={{ fontSize: 9.5 }}
                          >
                            {dp.gateVerdict}
                          </span>
                        ) : (
                          <span className="ck-pill ck-pill-muted">PENDING</span>
                        )}
                      </td>
                      <td>
                        <button
                          type="button"
                          className="ck-src-btn ck-src-btn-l2"
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenArtifact('lab_report', item);
                          }}
                        >
                          <FileText size={10} aria-hidden />
                          <span>report.json</span>
                        </button>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>
        </div>
      )}

      {/* Separate Hardware Track: Parallel Repo Factory (x86_64 DDR5 · :18400) */}
      {(focusDim === 'repo_factory' || repoBench.series.length > 0) && (
        <div className="ck-card" style={{ borderLeft: '4px solid #0d9488' }} data-testid="repo-factory-benchmark-ledger">
          <div className="ck-card-title">
            <span>Separate Hardware Stratum — Parallel Repo Factory (x86_64 DDR5 · Live :18400)</span>
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              <span className="ck-pill ck-pill-l2 ck-mono">
                {repoBench.completedCount} verified · {repoBench.activeRunning ? 'running now' : 'idle (latest shown)'}
              </span>
              {onOpenTrackB && (
                <button type="button" className="ck-btn ck-btn-ghost" style={{ padding: '3px 9px', fontSize: 11 }} onClick={onOpenTrackB}>
                  Open Track B →
                </button>
              )}
            </div>
          </div>
          <div style={{ overflowX: 'auto' }}>
            <table className="ck-table">
              <thead>
                <tr>
                  <th>Run</th>
                  <th>Norm. Decode (vs 50.0 tok/s DDR5)</th>
                  <th>Useful Decode</th>
                  <th>Client TTFT</th>
                  <th>KV-Cartridge Speedup</th>
                  <th>Peak RSS</th>
                  <th>Parity</th>
                  <th>Host / Model</th>
                </tr>
              </thead>
              <tbody>
                {repoBench.series.length === 0 ? (
                  <tr>
                    <td colSpan={8} style={{ textAlign: 'center', color: '#64748b', padding: 14 }}>
                      Awaiting completed Track B runs from {trackBApiBase ?? ':18400'}.
                    </td>
                  </tr>
                ) : (
                  [...repoBench.series].reverse().map((pt) => (
                    <tr key={pt.runId} className={pt.guardPassed ? 'winner-row' : 'blocked-row'}>
                      <td>
                        <strong>{pt.label}</strong> · <span className="ck-mono" style={{ fontSize: 11 }}>{pt.runId}</span>
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 800, color: pt.guardPassed ? '#0f766e' : '#dc2626' }}>
                        {(pt.decodeTokS / REPO_FACTORY_ROOFLINE_TOK_S).toFixed(2)}× ({pt.pct.toFixed(1)}%)
                      </td>
                      <td className="ck-mono">{pt.decodeTokS.toFixed(2)} tok/s</td>
                      <td className="ck-mono">{pt.ttftMs !== null ? `${pt.ttftMs.toFixed(1)} ms` : 'N/A'}</td>
                      <td className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                        {pt.cartridgeSpeedup !== null ? `${pt.cartridgeSpeedup.toFixed(2)}×` : 'N/A'}
                      </td>
                      <td className="ck-mono">
                        {pt.peakRssGib !== null ? `${pt.peakRssGib.toFixed(2)} / ${pt.maxRssGib}G` : 'N/A'}
                      </td>
                      <td>
                        <strong style={{ color: pt.parity === 'PASS' ? '#059669' : '#dc2626' }}>{pt.parity}</strong>
                      </td>
                      <td className="ck-mono" style={{ fontSize: 10.5, color: '#475569' }}>
                        {pt.hostname} · {pt.modelFilename}
                      </td>
                    </tr>
                  ))
                )}
              </tbody>
            </table>
          </div>
        </div>
      )}
    </div>
  );
}
