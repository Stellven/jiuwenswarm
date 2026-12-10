import { useMemo, useState, type MouseEvent } from 'react';
import { FileText } from 'lucide-react';
import type {
  BenchmarkDimensionKey,
  CockpitSnapshot,
  LiveBenchmarkPoint,
} from './cockpitApi';
import {
  DIMENSION_META,
  ROOFLINE_DERIVATIONS,
  ROOFLINE_SVG_BOUNDS,
  computeNormalizedRooflineGeometry,
  formatRooflineSubstitution,
  rooflineRampPct,
  rooflineXForIntensity,
  rooflineYForAttainment,
  type CockpitArtifactKind,
  type NormalizedRooflinePoint,
} from './cockpitModel';
import {
  REPO_FACTORY_ROOFLINE_SPEC,
  REPO_FACTORY_ROOFLINE_TOK_S,
  computeRepoFactoryBenchmark,
  type RepoFactoryBenchmarkPoint,
  type TrackBRun,
} from './trackB/trackBApi';

export type BenchmarkFocusDim = 'all' | BenchmarkDimensionKey | 'repo_factory';

interface LiveBenchmarkingPageProps {
  snapshot: CockpitSnapshot | null;
  focusDim: BenchmarkFocusDim;
  selectedCycleIndex: number | null;
  trackBRuns?: TrackBRun[];
  trackBOnline?: boolean;
  trackBApiBase?: string;
  onChangeFocusDim: (dim: BenchmarkFocusDim) => void;
  onSelectCycle: (seriesIdx: number) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  onOpenTrackB?: () => void;
}

type RooflineTooltipState =
  | {
      kind: 'spark';
      node: NormalizedRooflinePoint;
      left: number;
      top: number;
    }
  | {
      kind: 'repo';
      node: {
        point: RepoFactoryBenchmarkPoint;
        normIntensity: number;
        localRoofPct: number;
        headroomPct: number;
      };
      left: number;
      top: number;
    };

const CORE_SPARK_DIMS: Array<'decode' | 'ttft'> = ['decode', 'ttft'];

export function LiveBenchmarkingPage({
  snapshot,
  focusDim,
  selectedCycleIndex,
  trackBRuns = [],
  trackBOnline = false,
  trackBApiBase,
  onChangeFocusDim,
  onSelectCycle,
  onOpenArtifact,
  onOpenTrackB,
}: LiveBenchmarkingPageProps) {
  const [expandedRoofline, setExpandedRoofline] = useState<Record<'decode' | 'ttft' | 'repo_factory', boolean>>({
    decode: false,
    ttft: false,
    repo_factory: false,
  });
  const [hovered, setHovered] = useState<RooflineTooltipState | null>(null);

  const repoBench = useMemo(() => computeRepoFactoryBenchmark(trackBRuns), [trackBRuns]);
  const bench = snapshot?.live_benchmark;
  const series = useMemo(() => bench?.series ?? [], [bench?.series]);
  const scorecard = bench?.latest_scorecard;
  const measuredSeries = useMemo(() => series.filter((pt) => pt.measured), [series]);
  const hasMeasured = measuredSeries.length > 0;

  const activeScorecardPoint = useMemo(() => {
    if (selectedCycleIndex !== null && series[selectedCycleIndex]?.measured) {
      return series[selectedCycleIndex];
    }
    return measuredSeries.length > 0 ? measuredSeries[measuredSeries.length - 1] : null;
  }, [measuredSeries, selectedCycleIndex, series]);

  const roofGeom = useMemo(() => computeNormalizedRooflineGeometry(series), [series]);

  // Map Track B Repo Factory (x86_64 DDR5 Memory-Bandwidth Bound Decode) onto the left ramp I* < 1.0
  const repoRoofPoints = useMemo(() => {
    const pts = repoBench.series;
    return pts.map((pt, idx) => {
      const progress = pts.length <= 1 ? 0.5 : idx / (pts.length - 1);
      const minFeasibleI = pt.pct / 100;
      const normIntensity = Number(
        Math.min(0.96, Math.max(minFeasibleI + 0.06, 0.78 + progress * 0.10)).toFixed(3),
      );
      const localRoofPct = Number(rooflineRampPct(normIntensity).toFixed(1));
      const headroomPct = Number(Math.max(0, localRoofPct - pt.pct).toFixed(1));
      return {
        point: pt,
        normIntensity,
        localRoofPct,
        headroomPct,
        x: rooflineXForIntensity(normIntensity),
        y: rooflineYForAttainment(pt.pct),
        isLatest: idx === pts.length - 1,
      };
    });
  }, [repoBench.series]);

  const showDecode = focusDim === 'all' || focusDim === 'decode' || focusDim === 'mem' || focusDim === 'quality' || focusDim === 'p99';
  const showTtft = focusDim === 'all' || focusDim === 'ttft' || focusDim === 'mem' || focusDim === 'quality' || focusDim === 'p99';
  const showRepo = focusDim === 'all' || focusDim === 'repo_factory';

  // Primary non-smoke climb trajectories (so real MiMo runs trace a clean arrow toward the roofline)
  const decodeMimoTrajectory = useMemo(
    () => roofGeom.decodePoints.filter((n) => !n.isSmoke),
    [roofGeom.decodePoints],
  );
  const ttftMimoTrajectory = useMemo(
    () => roofGeom.ttftPoints.filter((n) => !n.isSmoke),
    [roofGeom.ttftPoints],
  );

  const latestDecodeNode =
    decodeMimoTrajectory.length > 0
      ? decodeMimoTrajectory[decodeMimoTrajectory.length - 1]
      : roofGeom.decodePoints[roofGeom.decodePoints.length - 1] ?? null;
  const latestTtftNode =
    ttftMimoTrajectory.length > 0
      ? ttftMimoTrajectory[ttftMimoTrajectory.length - 1]
      : roofGeom.ttftPoints[roofGeom.ttftPoints.length - 1] ?? null;
  const latestRepoNode = repoRoofPoints[repoRoofPoints.length - 1] ?? null;

  // Map cycle -> normalized intensities for the ledger table below
  const intensityByCycle = useMemo(() => {
    const map = new Map<number, { decodeI?: number; ttftI?: number }>();
    for (const d of roofGeom.decodePoints) {
      const prev = map.get(d.point.cycle) ?? {};
      prev.decodeI = d.normIntensity;
      map.set(d.point.cycle, prev);
    }
    for (const t of roofGeom.ttftPoints) {
      const prev = map.get(t.point.cycle) ?? {};
      prev.ttftI = t.normIntensity;
      map.set(t.point.cycle, prev);
    }
    return map;
  }, [roofGeom.decodePoints, roofGeom.ttftPoints]);

  const toggleRooflineCalc = (key: 'decode' | 'ttft' | 'repo_factory') => {
    setExpandedRoofline((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const handleSparkHover = (evt: MouseEvent<SVGGElement>, node: NormalizedRooflinePoint) => {
    const wrap = evt.currentTarget.closest('.ck-chart-wrap');
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const left = Math.min(Math.max(12, rect.width - 285), Math.max(12, evt.clientX - rect.left + 14));
    const top = Math.max(8, evt.clientY - rect.top - 48);
    setHovered({ kind: 'spark', node, left, top });
  };

  const handleRepoHover = (
    evt: MouseEvent<SVGGElement>,
    node: { point: RepoFactoryBenchmarkPoint; normIntensity: number; localRoofPct: number; headroomPct: number },
  ) => {
    const wrap = evt.currentTarget.closest('.ck-chart-wrap');
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const left = Math.min(Math.max(12, rect.width - 285), Math.max(12, evt.clientX - rect.left + 14));
    const top = Math.max(8, evt.clientY - rect.top - 48);
    setHovered({ kind: 'repo', node, left, top });
  };

  const memDim = activeScorecardPoint?.dimensions.mem ?? scorecard?.dimensions.mem;
  const qualDim = activeScorecardPoint?.dimensions.quality ?? scorecard?.dimensions.quality;
  const p99Dim = activeScorecardPoint?.dimensions.p99 ?? scorecard?.dimensions.p99;
  const { plotLeft, plotRight, plotTop, plotBottom, width, height } = ROOFLINE_SVG_BOUNDS;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-live-benchmarking">
      {/* Core Roofline Scorecards: Throughput (Memory Ramp), Client TTFT (Compute Ceiling), Repo Factory (x86 Ramp) */}
      <div className="ck-kpi-grid-3" data-testid="benchmark-scorecards">
        {CORE_SPARK_DIMS.map((dimKey) => {
          const meta = DIMENSION_META[dimKey];
          const dim = activeScorecardPoint?.dimensions[dimKey] ?? scorecard?.dimensions[dimKey];
          const isFocus = focusDim === dimKey;
          const isMeasured = Boolean(dim?.measured && dim.pct !== null);
          const isFail = Boolean(dim?.guard_failed);
          const isExp = Boolean(expandedRoofline[dimKey]);
          const regimeLabel =
            dimKey === 'decode' ? 'Memory-Bound Ramp · I* < 1.0' : 'Compute-Bound Ceiling · I* ≥ 1.0';
          return (
            <div
              key={dimKey}
              role="button"
              tabIndex={0}
              className="ck-kpi-card is-clickable"
              style={{
                borderTop: `3px solid ${meta.color}`,
                ...(isFocus ? { boxShadow: `0 0 0 2px ${meta.color}40`, background: '#fafcff' } : {}),
              }}
              onClick={() => onChangeFocusDim(isFocus ? 'all' : dimKey)}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  onChangeFocusDim(isFocus ? 'all' : dimKey);
                }
              }}
              data-testid={`scorecard-${dimKey}`}
            >
              <div className="ck-kpi-top">
                <span>
                  {meta.num}. {meta.title}
                </span>
                <span
                  className="ck-mono"
                  style={{
                    color: !isMeasured ? '#d97706' : isFail ? '#dc2626' : '#059669',
                    fontWeight: 750,
                  }}
                >
                  {isMeasured ? (dim?.delta ?? 'measured') : 'pending seam'}
                </span>
              </div>
              <div className="ck-kpi-val" style={{ fontSize: 21, color: meta.color }}>
                {isMeasured && dim && dim.pct !== null ? `${dim.pct.toFixed(1)}%` : '—'}{' '}
                <span style={{ fontSize: 12, fontWeight: 650, color: '#64748b' }}>
                  ({dim?.raw_display ?? 'N/A'})
                </span>
              </div>
              <span className="ck-bar-track-full">
                <span
                  className="ck-bar-fill"
                  style={{
                    width: `${isMeasured && dim && dim.pct !== null ? dim.pct : 0}%`,
                    background: isFail ? '#dc2626' : meta.color,
                  }}
                />
              </span>
              <div className="ck-roof-foot">
                <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
                  {regimeLabel} · {meta.ceilingHint}
                </span>
                <button
                  type="button"
                  className={`ck-roof-toggle-btn ${isExp ? 'open' : ''}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleRooflineCalc(dimKey);
                  }}
                  data-testid={`roofline-derive-${dimKey}`}
                >
                  {isExp ? '▴ Hide' : '▾ Derive'}
                </button>
              </div>
            </div>
          );
        })}

        {/* 3. Repo Factory (Parallel Track B · Standalone :18400 Live Decode Metric on Memory Ramp) */}
        {(() => {
          const rf = repoBench.latest;
          const isRepoFocus = focusDim === 'repo_factory';
          const isExp = Boolean(expandedRoofline.repo_factory);
          const isFail = Boolean(rf && !rf.guardPassed);
          const col = REPO_FACTORY_ROOFLINE_SPEC.color;
          return (
            <div
              role="button"
              tabIndex={0}
              className="ck-kpi-card is-clickable"
              style={{
                borderTop: `3px solid ${col}`,
                ...(isRepoFocus ? { boxShadow: `0 0 0 2px ${col}40`, background: '#f0fdfa' } : {}),
              }}
              onClick={() => onChangeFocusDim(isRepoFocus ? 'all' : 'repo_factory')}
              onKeyDown={(e) => {
                if (e.key === 'Enter' || e.key === ' ') {
                  e.preventDefault();
                  onChangeFocusDim(isRepoFocus ? 'all' : 'repo_factory');
                }
              }}
              data-testid="scorecard-repo_factory"
            >
              <div className="ck-kpi-top">
                <span>3. REPO FACTORY (x86 DECODE)</span>
                <span
                  className="ck-mono"
                  style={{
                    color: !rf ? '#d97706' : isFail ? '#dc2626' : '#0f766e',
                    fontWeight: 750,
                  }}
                >
                  {repoBench.activeRunning
                    ? '● running'
                    : rf
                      ? rf.deltaStr
                      : trackBOnline
                        ? 'no runs'
                        : ':18400 offline'}
                </span>
              </div>
              <div className="ck-kpi-val" style={{ fontSize: 21, color: col }}>
                {rf ? `${rf.pct.toFixed(1)}%` : '—'}{' '}
                <span style={{ fontSize: 12, fontWeight: 650, color: '#64748b' }}>
                  ({rf ? `${rf.decodeTokS.toFixed(1)} tok/s` : 'Awaiting Track B'})
                </span>
              </div>
              <span className="ck-bar-track-full">
                <span
                  className="ck-bar-fill"
                  style={{
                    width: `${rf ? rf.pct : 0}%`,
                    background: isFail ? '#dc2626' : col,
                  }}
                />
              </span>
              <div className="ck-roof-foot">
                <span className="ck-kpi-sub" style={{ fontSize: 10.2 }}>
                  Memory-Bound Ramp · Roofline {REPO_FACTORY_ROOFLINE_TOK_S.toFixed(1)} tok/s DDR5
                </span>
                <button
                  type="button"
                  className={`ck-roof-toggle-btn ${isExp ? 'open' : ''}`}
                  onClick={(e) => {
                    e.stopPropagation();
                    toggleRooflineCalc('repo_factory');
                  }}
                  data-testid="roofline-derive-repo_factory"
                >
                  {isExp ? '▴ Hide' : '▾ Derive'}
                </button>
              </div>
            </div>
          );
        })()}
      </div>

      {/* Compact Hard Guardrails Strip (Not Roofline Axes — Pass/Fail Admission Gates) */}
      <div className="ck-guard-strip" data-testid="roofline-guard-strip">
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <strong style={{ fontSize: 10.5, letterSpacing: '0.04em', color: '#475569', textTransform: 'uppercase' }}>
            Hard Safety Guards ({activeScorecardPoint?.generation_label ?? 'Latest'}):
          </strong>
          <span
            className={`ck-guard-chip ${
              !memDim?.measured ? 'is-pending' : memDim.guard_failed ? 'is-fail' : 'is-pass'
            }`}
          >
            Peak Mem (cgroup): {memDim?.measured ? memDim.raw_display : 'unmeasured'} / 108G{' '}
            {memDim?.measured ? (memDim.guard_failed ? '✗' : '✓') : ''}
          </span>
          <span
            className={`ck-guard-chip ${
              !qualDim?.measured ? 'is-pending' : qualDim.guard_failed ? 'is-fail' : 'is-pass'
            }`}
          >
            Parity / Exactness: {qualDim?.measured ? qualDim.raw_display : 'unmeasured'}{' '}
            {qualDim?.measured ? (qualDim.guard_failed ? '✗' : '✓') : ''}
          </span>
          <span
            className={`ck-guard-chip ${
              !p99Dim?.measured ? 'is-pending' : p99Dim.guard_failed ? 'is-fail' : 'is-pass'
            }`}
          >
            P99 Tail: {p99Dim?.measured ? p99Dim.raw_display : 'pending seam'}
          </span>
        </div>
        <span className="ck-mono" style={{ fontSize: 10.5, color: '#64748b' }}>
          Roofline Axes = Throughput &amp; TTFT vs. Normalized AI (I*)
        </span>
      </div>

      {/* Expandable Roofline Derivation Panel for Repo Factory */}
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
                3. REPO FACTORY
              </span>
              <strong style={{ fontSize: 13, color: '#0f172a' }}>{REPO_FACTORY_ROOFLINE_SPEC.shortTitle}</strong>
              <span style={{ fontSize: 11, color: '#64748b' }}>· {REPO_FACTORY_ROOFLINE_SPEC.bound}</span>
            </div>
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              {onOpenTrackB && (
                <button type="button" className="ck-src-btn ck-src-btn-l2" onClick={onOpenTrackB}>
                  <span>Open Track B Tab →</span>
                </button>
              )}
              <button
                type="button"
                className="ck-roof-toggle-btn open"
                onClick={() => toggleRooflineCalc('repo_factory')}
              >
                ✕ Collapse
              </button>
            </div>
          </div>

          <div style={{ marginTop: 6, fontSize: 11.5, color: '#475569' }}>
            <strong>Physical Reason:</strong> {REPO_FACTORY_ROOFLINE_SPEC.whyLimit}
          </div>

          <div className="ck-roof-panel-grid">
            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>1. Physical Inputs (x86 Host + Model)</span>
                <span className="ck-mono" style={{ color: '#0f766e' }}>
                  {repoBench.latest?.hostname ?? 'tpcbluezone2'}
                </span>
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
                <span className="ck-mono" style={{ color: '#b45309' }}>100% Optimal Limit</span>
              </div>
              <div className="ck-roof-formula">{REPO_FACTORY_ROOFLINE_SPEC.formula}</div>
            </div>

            <div className="ck-roof-box">
              <div className="ck-roof-box-title" style={{ color: REPO_FACTORY_ROOFLINE_SPEC.color }}>
                <span>3. Live Track B Substitution</span>
                <span className="ck-mono" style={{ color: '#0f766e' }}>
                  {repoBench.latest ? repoBench.latest.runId : 'Standby'}
                </span>
              </div>
              <div style={{ fontSize: 11.3, color: '#334155', lineHeight: 1.55 }}>
                {repoBench.latest ? (
                  <>
                    <div>
                      <strong>Observed ({repoBench.latest.runId}):</strong>{' '}
                      <span className="ck-mono">
                        {repoBench.latest.decodeTokS.toFixed(2)} tok/s ÷ {REPO_FACTORY_ROOFLINE_TOK_S.toFixed(1)} tok/s ={' '}
                        <strong style={{ color: '#0f766e' }}>{repoBench.latest.pct.toFixed(1)}%</strong>
                      </span>
                    </div>
                    <div style={{ marginTop: 4 }}>
                      <strong>Companion Telemetry:</strong> TTFT{' '}
                      <span className="ck-mono">
                        {repoBench.latest.ttftMs !== null ? `${repoBench.latest.ttftMs} ms` : 'N/A'}
                      </span>{' '}
                      · KV-Cartridge{' '}
                      <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                        {repoBench.latest.cartridgeSpeedup !== null
                          ? `${repoBench.latest.cartridgeSpeedup.toFixed(2)}×`
                          : 'N/A'}
                      </span>{' '}
                      · Peak RSS{' '}
                      <span className="ck-mono">
                        {repoBench.latest.peakRssGib !== null ? `${repoBench.latest.peakRssGib.toFixed(2)} GiB` : 'N/A'}
                      </span>{' '}
                      · Parity <span className="ck-mono">{repoBench.latest.parity}</span>
                    </div>
                  </>
                ) : (
                  <div>
                    No completed Track B run found on <code>{trackBApiBase ?? ':18400'}</code> yet.
                  </div>
                )}
              </div>
              <div className="ck-roof-qa">
                <strong>{REPO_FACTORY_ROOFLINE_SPEC.qaTitle}</strong>
                <div>{REPO_FACTORY_ROOFLINE_SPEC.qaAnswer}</div>
              </div>
            </div>
          </div>
        </div>
      )}

      {/* Expandable Roofline Derivation Panels for Decode & Client TTFT */}
      {CORE_SPARK_DIMS.filter((k) => expandedRoofline[k]).map((dimKey) => {
        const spec = ROOFLINE_DERIVATIONS[dimKey];
        const dim = activeScorecardPoint?.dimensions[dimKey] ?? scorecard?.dimensions[dimKey];
        const sub = formatRooflineSubstitution(dimKey, dim, activeScorecardPoint);
        return (
          <div
            key={`derive-${dimKey}`}
            className="ck-roof-panel"
            style={{ borderLeft: `4px solid ${spec.color}` }}
            data-testid={`roofline-panel-${dimKey}`}
          >
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 10, flexWrap: 'wrap' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                <span
                  className="ck-pill"
                  style={{ background: spec.soft, color: spec.color, borderColor: spec.border }}
                >
                  {spec.label}
                </span>
                <strong style={{ fontSize: 13, color: '#0f172a' }}>{spec.shortTitle}</strong>
                <span style={{ fontSize: 11, color: '#64748b' }}>· {spec.bound}</span>
              </div>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <button
                  type="button"
                  className="ck-src-btn"
                  onClick={() => onOpenArtifact('intent_spec', activeScorecardPoint ?? undefined)}
                >
                  <FileText size={10} aria-hidden />
                  <span>spark-target-spec.md</span>
                </button>
                <button
                  type="button"
                  className="ck-roof-toggle-btn open"
                  onClick={() => toggleRooflineCalc(dimKey)}
                >
                  ✕ Collapse
                </button>
              </div>
            </div>

            <div style={{ marginTop: 6, fontSize: 11.5, color: '#475569' }}>
              <strong>Physical Reason:</strong> {spec.whyLimit}
            </div>

            <div className="ck-roof-panel-grid">
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>1. Physical Inputs (Hardware + Workload)</span>
                  <span className="ck-pill ck-pill-muted" style={{ fontSize: 9, padding: '1px 6px' }}>
                    Spec + Contract
                  </span>
                </div>
                <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                  {spec.inputs.map(([lbl, val]) => (
                    <div
                      key={lbl}
                      style={{
                        display: 'flex',
                        justifyContent: 'space-between',
                        gap: 10,
                        fontSize: 10.8,
                        borderBottom: '1px solid #e2e8f0',
                        paddingBottom: 3,
                      }}
                    >
                      <span style={{ color: '#475569', fontWeight: 600, whiteSpace: 'nowrap' }}>{lbl}</span>
                      <span className="ck-mono" style={{ color: '#0f172a', fontWeight: 650, textAlign: 'right' }}>
                        {val}
                      </span>
                    </div>
                  ))}
                </div>
              </div>

              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>2. Step-by-Step Roofline Arithmetic</span>
                  <span className="ck-pill ck-pill-amber" style={{ fontSize: 9, padding: '1px 6px' }}>
                    100% Optimal Limit
                  </span>
                </div>
                <div className="ck-roof-formula">{spec.formulaBlock}</div>
              </div>

              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>
                    3. Live Substitution ({activeScorecardPoint?.generation_label ?? 'Standby'}) &amp; Q&amp;A
                  </span>
                  <span
                    className={`ck-pill ${sub.isPendingSeam ? 'ck-pill-amber' : 'ck-pill-l2'}`}
                    style={{ fontSize: 9, padding: '1px 6px' }}
                  >
                    {sub.isPendingSeam ? 'Unmeasured Seam' : 'From report.json'}
                  </span>
                </div>
                <div
                  className="ck-mono"
                  style={{
                    background: sub.isPendingSeam ? '#fffbeb' : spec.soft,
                    border: `1px solid ${sub.isPendingSeam ? '#fde68a' : spec.border}`,
                    borderRadius: 7,
                    padding: '7px 9px',
                    fontSize: 10.5,
                    fontWeight: 750,
                    color: sub.isPendingSeam ? '#b45309' : spec.color,
                  }}
                >
                  {sub.scoreRule}
                </div>
                <div style={{ marginTop: 6, fontSize: 10.8, color: '#334155' }}>
                  <strong>Why not 100% yet?</strong> {sub.gapExplain}
                </div>
                <div className="ck-roof-qa">
                  <strong>{spec.qaTitle}</strong>
                  <br />
                  {spec.qaAnswer}
                </div>
              </div>
            </div>
          </div>
        );
      })}

      {/* THE ONLY CHART: Classic Normalized Roofline (Ramp I* < 1.0 → Ridge I* = 1.0 → 100% Ceiling I* ≥ 1.0) */}
      <div className="ck-card" style={{ padding: '14px 18px' }} data-testid="live-roofline-chart-card">
        <div className="ck-card-title" style={{ marginBottom: 8, flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
            <span>Normalized Roofline Model — Throughput &amp; TTFT vs. Arithmetic Intensity</span>
            <span className="ck-pill ck-pill-amber ck-mono" style={{ fontSize: 9.8 }}>
              y_roof(I*) = min(I*, 1.0) · Ridge I* = 1.0
            </span>
            <span
              className={`ck-pill ${
                bench?.source === 'lab_measurement_index' || hasMeasured ? 'ck-pill-l2' : 'ck-pill-amber'
              }`}
              style={{ fontSize: 9.5 }}
            >
              {bench?.source === 'lab_measurement_index'
                ? ':19220/v1/measurements (live)'
                : hasMeasured
                  ? 'Source: Lab report.json'
                  : 'Pending Lab Seam'}
            </span>
          </div>

          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap', fontSize: 10.8 }}>
            <span className="ck-mono" style={{ color: '#2563eb', fontWeight: 750 }}>
              ● Decode (Ramp I*&lt;1)
            </span>
            <span className="ck-mono" style={{ color: '#7c3aed', fontWeight: 750 }}>
              ◆ TTFT (Ceiling I*≥1)
            </span>
            {repoRoofPoints.length > 0 && (
              <span className="ck-mono" style={{ color: '#0d9488', fontWeight: 750 }}>
                ◆ Repo Factory x86 (I*&lt;1)
              </span>
            )}
            {focusDim !== 'all' && (
              <button
                type="button"
                className="ck-btn ck-btn-ghost"
                style={{ padding: '3px 9px', fontSize: 10.8 }}
                onClick={() => onChangeFocusDim('all')}
              >
                Show All on Roofline
              </button>
            )}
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

        <div className="ck-chart-wrap" style={{ position: 'relative' }}>
          {hovered && (
            <div
              className="ck-chart-tooltip"
              style={{ left: hovered.left, top: hovered.top }}
              data-testid="benchmark-chart-tooltip"
            >
              {hovered.kind === 'spark' ? (
                <>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 5, gap: 10 }}>
                    <strong style={{ fontSize: 12.2 }}>
                      {hovered.node.point.generation_label} · {hovered.node.kind === 'decode' ? 'Decode Throughput' : 'Client TTFT'}
                    </strong>
                    <span
                      className="ck-mono"
                      style={{ color: hovered.node.kind === 'decode' ? '#60a5fa' : '#c4b5fd', fontWeight: 800 }}
                    >
                      {hovered.node.attainedPct.toFixed(1)}%
                    </span>
                  </div>
                  <div style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '3px 12px', fontSize: 10.8, color: '#cbd5e1' }}>
                    <span>Measured Value:</span>
                    <span className="ck-mono" style={{ color: '#ffffff', fontWeight: 750 }}>
                      {hovered.node.rawDisplay}
                    </span>
                    <span>Normalized AI (I*):</span>
                    <span className="ck-mono" style={{ color: '#fcd34d' }}>
                      {hovered.node.normIntensity.toFixed(2)}× I_ridge
                    </span>
                    <span>Local Roofline Limit:</span>
                    <span className="ck-mono">{hovered.node.localRoofPct.toFixed(1)}%</span>
                    <span>Headroom to Roof:</span>
                    <span className="ck-mono" style={{ color: '#fbbf24' }}>
                      {hovered.node.headroomPct.toFixed(1)} pt
                    </span>
                    <span>Peak Mem Guard:</span>
                    <span className="ck-mono">
                      {hovered.node.point.dimensions.mem.measured
                        ? hovered.node.point.dimensions.mem.raw_display
                        : 'N/A'}
                    </span>
                  </div>
                  <div
                    style={{
                      marginTop: 5,
                      paddingTop: 5,
                      borderTop: '1px solid rgba(148,163,184,0.25)',
                      fontSize: 10,
                      color: '#94a3b8',
                    }}
                  >
                    {hovered.node.point.task_id ?? hovered.node.point.driver.label}
                  </div>
                </>
              ) : (
                <>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 5, gap: 10 }}>
                    <strong style={{ fontSize: 12.2 }}>
                      Repo Factory · {hovered.node.point.label}
                    </strong>
                    <span className="ck-mono" style={{ color: '#5eead4', fontWeight: 800 }}>
                      {hovered.node.point.pct.toFixed(1)}%
                    </span>
                  </div>
                  <div style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '3px 12px', fontSize: 10.8, color: '#cbd5e1' }}>
                    <span>x86 CPU Decode:</span>
                    <span className="ck-mono" style={{ color: '#ffffff', fontWeight: 750 }}>
                      {hovered.node.point.decodeTokS.toFixed(2)} tok/s
                    </span>
                    <span>Normalized AI (I*):</span>
                    <span className="ck-mono" style={{ color: '#fcd34d' }}>
                      {hovered.node.normIntensity.toFixed(2)}× I_ridge
                    </span>
                    <span>KV-Cartridge Speedup:</span>
                    <span className="ck-mono" style={{ color: '#34d399' }}>
                      {hovered.node.point.cartridgeSpeedup !== null
                        ? `${hovered.node.point.cartridgeSpeedup.toFixed(2)}×`
                        : 'N/A'}
                    </span>
                    <span>Host / Run:</span>
                    <span className="ck-mono">{hovered.node.point.runId}</span>
                  </div>
                </>
              )}
            </div>
          )}

          <svg
            viewBox={`0 0 ${width} ${height}`}
            width="100%"
            style={{ maxHeight: 376 }}
            xmlns="http://www.w3.org/2000/svg"
            data-testid="normalized-roofline-svg"
          >
            <defs>
              <linearGradient id="ck-roof-ramp-fill" x1="0%" y1="0%" x2="0%" y2="100%">
                <stop offset="0%" stopColor="#2563eb" stopOpacity="0.14" />
                <stop offset="100%" stopColor="#2563eb" stopOpacity="0.02" />
              </linearGradient>
              <linearGradient id="ck-roof-ceil-fill" x1="0%" y1="0%" x2="0%" y2="100%">
                <stop offset="0%" stopColor="#7c3aed" stopOpacity="0.12" />
                <stop offset="100%" stopColor="#7c3aed" stopOpacity="0.02" />
              </linearGradient>
              <marker id="ck-arrow-decode" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#2563eb" />
              </marker>
              <marker id="ck-arrow-ttft" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto-start-reverse">
                <path d="M 0 1 L 10 5 L 0 9 z" fill="#7c3aed" />
              </marker>
            </defs>

            {/* Feasible Under-Roofline Shaded Regions: Memory Ramp (Left) & Compute Ceiling (Right) */}
            <path d={roofGeom.rampFillPath} fill="url(#ck-roof-ramp-fill)" />
            <path d={roofGeom.ceilingFillPath} fill="url(#ck-roof-ceil-fill)" />

            {/* Horizontal Grid Lines: 0%, 25%, 50%, 75%, 100% */}
            {[100, 75, 50, 25, 0].map((pct) => {
              const y = rooflineYForAttainment(pct);
              return (
                <g key={`y-${pct}`}>
                  <line
                    x1={plotLeft}
                    y1={y}
                    x2={plotRight}
                    y2={y}
                    stroke={pct === 0 ? '#94a3b8' : pct === 100 ? '#fcd34d' : '#e2e8f0'}
                    strokeWidth={pct === 0 ? 1.6 : 1}
                    strokeDasharray={pct === 100 ? '5,5' : pct > 0 ? '3,4' : undefined}
                  />
                  <text
                    x={plotLeft - 10}
                    y={y + 4}
                    textAnchor="end"
                    fill={pct === 100 ? '#b45309' : '#64748b'}
                    fontSize={pct === 100 ? 11 : 10}
                    fontWeight={pct === 100 ? 800 : 650}
                    fontFamily="SF Mono,Menlo,monospace"
                  >
                    {pct}%
                  </text>
                </g>
              );
            })}

            {/* Vertical Grid Lines: Normalized Arithmetic Intensity I* = 0.0 .. 2.0 */}
            {[0, 0.25, 0.5, 0.75, 1.0, 1.25, 1.5, 1.75, 2.0].map((intensity) => {
              const x = rooflineXForIntensity(intensity);
              const isRidge = intensity === 1.0;
              return (
                <g key={`x-${intensity}`}>
                  <line
                    x1={x}
                    y1={plotTop}
                    x2={x}
                    y2={plotBottom}
                    stroke={intensity === 0 ? '#94a3b8' : isRidge ? '#d97706' : '#e2e8f0'}
                    strokeWidth={intensity === 0 ? 1.6 : isRidge ? 1.8 : 1}
                    strokeDasharray={isRidge ? '6,4' : intensity > 0 ? '3,4' : undefined}
                  />
                  <text
                    x={x}
                    y={plotBottom + 18}
                    textAnchor="middle"
                    fill={isRidge ? '#b45309' : '#475569'}
                    fontSize={isRidge ? 10.8 : 10}
                    fontWeight={isRidge ? 800 : 650}
                    fontFamily="SF Mono,Menlo,monospace"
                  >
                    {isRidge ? '1.00 (Ridge)' : intensity.toFixed(2)}
                  </text>
                </g>
              );
            })}

            {/* Axis Titles */}
            <text
              x={(plotLeft + plotRight) / 2}
              y={plotBottom + 44}
              textAnchor="middle"
              fill="#0f172a"
              fontSize="11.5"
              fontWeight="800"
              letterSpacing="0.02em"
            >
              Normalized Arithmetic Intensity   ( I* = I / I_ridge  ·  FLOPs / Byte )
            </text>
            <text
              x="22"
              y={(plotTop + plotBottom) / 2}
              textAnchor="middle"
              fill="#0f172a"
              fontSize="11.5"
              fontWeight="800"
              transform={`rotate(-90 22 ${(plotTop + plotBottom) / 2})`}
            >
              Throughput / TTFT (% of Roofline)
            </text>

            {/* Region Watermark Labels */}
            <text
              x={plotLeft + 22}
              y={plotTop + 26}
              fill="#1d4ed8"
              fontSize="10.2"
              fontWeight="800"
              opacity="0.82"
            >
              MEMORY-BANDWIDTH BOUND (Ramp · y = I* × 100%)
            </text>
            <text
              x={plotLeft + 22}
              y={plotTop + 41}
              fill="#64748b"
              fontSize="9.4"
              fontWeight="650"
            >
              Decode Throughput (LPDDR5x 234.8 GB/s → 54.8 tok/s · DDR5 60.9 GB/s → 50.0 tok/s)
            </text>

            <text
              x={roofGeom.ridgeX + 20}
              y={plotTop + 26}
              fill="#6d28d9"
              fontSize="10.2"
              fontWeight="800"
              opacity="0.84"
            >
              COMPUTE BOUND (Flat 100% Ceiling · I* ≥ 1.0)
            </text>
            <text
              x={roofGeom.ridgeX + 20}
              y={plotTop + 41}
              fill="#64748b"
              fontSize="9.4"
              fontWeight="650"
            >
              Client TTFT / Prefill (Blackwell Tensor Cores 316.5 TFLOP/s → 102 ms floor)
            </text>

            {/* THE CLASSIC ROOFLINE ENVELOPE (Ramp 0→Ridge, Flat Ceiling Ridge→2.0) */}
            <path
              d={roofGeom.rooflinePath}
              fill="none"
              stroke="#d97706"
              strokeWidth="3.6"
              strokeLinejoin="round"
              data-testid="roofline-envelope-path"
            />

            {/* Slanted Ramp Label along the diagonal */}
            <text
              x={rooflineXForIntensity(0.45)}
              y={rooflineYForAttainment(45) - 12}
              textAnchor="middle"
              fill="#b45309"
              fontSize="9.8"
              fontWeight="800"
              transform={`rotate(-23 ${rooflineXForIntensity(0.45)} ${rooflineYForAttainment(45) - 12})`}
            >
              BW ROOFLINE RAMP (100% Memory Limit)
            </text>

            {/* Flat Compute Ceiling Label */}
            <rect
              x={roofGeom.ridgeX + 185}
              y={plotTop - 26}
              width="290"
              height="20"
              rx="5"
              fill="#fffbeb"
              stroke="#fcd34d"
              strokeWidth="1.2"
            />
            <text
              x={roofGeom.ridgeX + 330}
              y={plotTop - 12.5}
              textAnchor="middle"
              fill="#b45309"
              fontSize="9.8"
              fontWeight="800"
            >
              COMPUTE ROOFLINE CEILING · 100% PEAK
            </text>

            {/* Ridge Point Marker (I* = 1.0, 100%) */}
            <g data-testid="roofline-ridge-point">
              <circle cx={roofGeom.ridgeX} cy={roofGeom.ridgeY} r="6.5" fill="#f59e0b" stroke="#ffffff" strokeWidth="2.2" />
              <rect
                x={roofGeom.ridgeX - 88}
                y={plotTop - 26}
                width="176"
                height="20"
                rx="10"
                fill="#fef3c7"
                stroke="#f59e0b"
                strokeWidth="1.3"
              />
              <text
                x={roofGeom.ridgeX}
                y={plotTop - 12.5}
                textAnchor="middle"
                fill="#92400e"
                fontSize="9.6"
                fontWeight="800"
                fontFamily="SF Mono,Menlo,monospace"
              >
                RIDGE POINT · I* = 1.0
              </text>
            </g>

            {/* DECODE THROUGHPUT TRAJECTORY & POINTS (Left Memory-Bandwidth Ramp, I* < 1.0) */}
            {showDecode && decodeMimoTrajectory.length >= 2 && (
              <path
                d={`M ${decodeMimoTrajectory.map((n) => `${n.x} ${n.y}`).join(' L ')}`}
                fill="none"
                stroke="#2563eb"
                strokeWidth="2.4"
                strokeDasharray="5,3"
                opacity="0.72"
                markerEnd="url(#ck-arrow-decode)"
                data-testid="decode-roofline-trajectory"
              />
            )}

            {showDecode &&
              roofGeom.decodePoints.map((node) => {
                const isSelected = selectedCycleIndex === node.seriesIndex;
                const isLatest = latestDecodeNode?.point.cycle === node.point.cycle;
                const isFail = !node.point.guard_passed;
                const col = isFail ? '#dc2626' : node.isSmoke ? '#60a5fa' : '#2563eb';
                const roofYAtX = rooflineYForAttainment(node.localRoofPct);
                return (
                  <g
                    key={`dec-${node.point.cycle}`}
                    style={{ cursor: 'pointer' }}
                    onMouseEnter={(e) => handleSparkHover(e, node)}
                    onMouseLeave={() => setHovered(null)}
                    onClick={() => onSelectCycle(node.seriesIndex)}
                    data-testid={isLatest ? 'roofline-latest-decode' : undefined}
                  >
                    {isLatest && (
                      <>
                        {/* Vertical headroom dashed line up to the Memory Ramp roof */}
                        <line
                          x1={node.x}
                          y1={roofYAtX}
                          x2={node.x}
                          y2={node.y}
                          stroke="#d97706"
                          strokeWidth="1.8"
                          strokeDasharray="4,3"
                        />
                        <circle cx={node.x} cy={node.y} r="13" fill="rgba(37,99,235,0.22)">
                          <animate attributeName="r" values="9;16;9" dur="1.8s" repeatCount="indefinite" />
                          <animate attributeName="opacity" values="0.65;0.12;0.65" dur="1.8s" repeatCount="indefinite" />
                        </circle>
                      </>
                    )}
                    <circle
                      cx={node.x}
                      cy={node.y}
                      r={isLatest || isSelected ? 7.2 : node.isSmoke ? 4.4 : 5.5}
                      fill={node.isSmoke ? '#ffffff' : col}
                      stroke={node.isSmoke ? '#2563eb' : '#ffffff'}
                      strokeWidth={node.isSmoke ? 2 : 2.2}
                    />
                    {isLatest && (
                      <g>
                        <rect
                          x={Math.max(plotLeft + 6, node.x - 94)}
                          y={Math.min(plotBottom - 26, node.y + 11)}
                          width="188"
                          height="20"
                          rx="6"
                          fill="#eff6ff"
                          stroke="#93c5fd"
                          strokeWidth="1.2"
                        />
                        <text
                          x={Math.max(plotLeft + 100, node.x)}
                          y={Math.min(plotBottom - 12.5, node.y + 24.5)}
                          textAnchor="middle"
                          fill="#1d4ed8"
                          fontSize="9.8"
                          fontWeight="800"
                          fontFamily="SF Mono,Menlo,monospace"
                        >
                          {node.point.generation_label} · {node.rawDisplay} ({node.attainedPct.toFixed(0)}%)
                        </text>
                      </g>
                    )}
                  </g>
                );
              })}

            {/* REPO FACTORY (Track B x86 CPU Decode) DIAMONDS ON MEMORY-BANDWIDTH RAMP */}
            {showRepo &&
              repoRoofPoints.map((node) => {
                const col = node.point.guardPassed ? '#0d9488' : '#dc2626';
                const roofYAtX = rooflineYForAttainment(node.localRoofPct);
                const r = node.isLatest ? 7.5 : 5.5;
                return (
                  <g
                    key={`repo-${node.point.runId}`}
                    style={{ cursor: onOpenTrackB ? 'pointer' : 'default' }}
                    onMouseEnter={(e) => handleRepoHover(e, node)}
                    onMouseLeave={() => setHovered(null)}
                    onClick={() => onOpenTrackB?.()}
                    data-testid={node.isLatest ? 'repo-factory-roofline-point' : undefined}
                  >
                    {node.isLatest && (
                      <>
                        <line
                          x1={node.x}
                          y1={roofYAtX}
                          x2={node.x}
                          y2={node.y}
                          stroke="#0d9488"
                          strokeWidth="1.5"
                          strokeDasharray="4,3"
                        />
                        <circle cx={node.x} cy={node.y} r="13" fill="rgba(13,148,136,0.2)">
                          <animate attributeName="r" values="9;16;9" dur="2s" repeatCount="indefinite" />
                          <animate attributeName="opacity" values="0.55;0.1;0.55" dur="2s" repeatCount="indefinite" />
                        </circle>
                      </>
                    )}
                    <polygon
                      points={`${node.x},${node.y - r} ${node.x + r},${node.y} ${node.x},${node.y + r} ${node.x - r},${node.y}`}
                      fill={col}
                      stroke="#ffffff"
                      strokeWidth="2"
                    />
                    {node.isLatest && (
                      <g>
                        <rect
                          x={node.x - 102}
                          y={node.y + 12}
                          width="204"
                          height="20"
                          rx="6"
                          fill="#f0fdfa"
                          stroke="#5eead4"
                          strokeWidth="1.2"
                        />
                        <text
                          x={node.x}
                          y={node.y + 25.5}
                          textAnchor="middle"
                          fill="#0f766e"
                          fontSize="9.6"
                          fontWeight="800"
                          fontFamily="SF Mono,Menlo,monospace"
                        >
                          Repo Factory · {node.point.decodeTokS.toFixed(1)} tok/s ({node.point.pct.toFixed(0)}%)
                        </text>
                      </g>
                    )}
                  </g>
                );
              })}

            {/* CLIENT TTFT / PREFILL TRAJECTORY & POINTS (Right Compute-Bound Ceiling, I* >= 1.0) */}
            {showTtft && ttftMimoTrajectory.length >= 2 && (
              <path
                d={`M ${ttftMimoTrajectory.map((n) => `${n.x} ${n.y}`).join(' L ')}`}
                fill="none"
                stroke="#7c3aed"
                strokeWidth="2.4"
                strokeDasharray="5,3"
                opacity="0.72"
                markerEnd="url(#ck-arrow-ttft)"
                data-testid="ttft-roofline-trajectory"
              />
            )}

            {showTtft &&
              roofGeom.ttftPoints.map((node) => {
                const isSelected = selectedCycleIndex === node.seriesIndex;
                const isLatest = latestTtftNode?.point.cycle === node.point.cycle;
                const isFail = !node.point.guard_passed;
                const col = isFail ? '#dc2626' : node.isSmoke ? '#a78bfa' : '#7c3aed';
                const r = isLatest || isSelected ? 7.4 : node.isSmoke ? 4.6 : 5.6;
                return (
                  <g
                    key={`ttft-${node.point.cycle}`}
                    style={{ cursor: 'pointer' }}
                    onMouseEnter={(e) => handleSparkHover(e, node)}
                    onMouseLeave={() => setHovered(null)}
                    onClick={() => onSelectCycle(node.seriesIndex)}
                    data-testid={isLatest ? 'roofline-latest-ttft' : undefined}
                  >
                    {isLatest && (
                      <>
                        {/* Vertical headroom bracket to the 100% Compute Ceiling */}
                        <line
                          x1={node.x}
                          y1={plotTop}
                          x2={node.x}
                          y2={node.y}
                          stroke="#d97706"
                          strokeWidth="1.8"
                          strokeDasharray="4,3"
                        />
                        <circle cx={node.x} cy={node.y} r="13" fill="rgba(124,58,237,0.22)">
                          <animate attributeName="r" values="9;16;9" dur="1.8s" repeatCount="indefinite" />
                          <animate attributeName="opacity" values="0.65;0.12;0.65" dur="1.8s" repeatCount="indefinite" />
                        </circle>
                      </>
                    )}
                    <polygon
                      points={`${node.x},${node.y - r} ${node.x + r},${node.y} ${node.x},${node.y + r} ${node.x - r},${node.y}`}
                      fill={node.isSmoke ? '#ffffff' : col}
                      stroke={node.isSmoke ? '#7c3aed' : '#ffffff'}
                      strokeWidth={node.isSmoke ? 2 : 2.2}
                    />
                    {isLatest && (
                      <g>
                        <rect
                          x={Math.min(plotRight - 196, node.x - 98)}
                          y={Math.max(plotTop + 48, node.y - 31)}
                          width="196"
                          height="20"
                          rx="6"
                          fill="#f5f3ff"
                          stroke="#c4b5fd"
                          strokeWidth="1.2"
                        />
                        <text
                          x={Math.min(plotRight - 98, node.x)}
                          y={Math.max(plotTop + 61.5, node.y - 17.5)}
                          textAnchor="middle"
                          fill="#6d28d9"
                          fontSize="9.8"
                          fontWeight="800"
                          fontFamily="SF Mono,Menlo,monospace"
                        >
                          {node.point.generation_label} · {node.rawDisplay} ({node.attainedPct.toFixed(1)}%)
                        </text>
                      </g>
                    )}
                  </g>
                );
              })}

            {/* Honest Empty State when zero measured points exist */}
            {roofGeom.decodePoints.length === 0 && roofGeom.ttftPoints.length === 0 && repoRoofPoints.length === 0 && (
              <text x={(plotLeft + plotRight) / 2} y={(plotTop + plotBottom) / 2} textAnchor="middle" fill="#64748b" fontSize="13" fontWeight="650">
                No Lab-verified Throughput or TTFT reports in snapshot yet — Roofline points appear automatically once reports land.
              </text>
            )}
          </svg>
        </div>

        {/* Concise Summary Footer Under the Roofline */}
        <div
          style={{
            display: 'flex',
            justifyContent: 'space-between',
            alignItems: 'center',
            flexWrap: 'wrap',
            gap: 8,
            marginTop: 6,
            paddingTop: 8,
            borderTop: '1px solid #e2e8f0',
            fontSize: 11,
            color: '#475569',
          }}
        >
          <span className="ck-mono">
            Latest Spark ({latestDecodeNode?.point.generation_label ?? '—'}): Decode{' '}
            <strong style={{ color: '#1d4ed8' }}>{latestDecodeNode?.rawDisplay ?? 'N/A'}</strong> @ I*={latestDecodeNode?.normIntensity.toFixed(2) ?? '—'}{' '}
            · Client TTFT <strong style={{ color: '#6d28d9' }}>{latestTtftNode?.rawDisplay ?? 'N/A'}</strong> @ I*={latestTtftNode?.normIntensity.toFixed(2) ?? '—'}
          </span>
          <span className="ck-mono" style={{ color: '#64748b' }}>
            {latestRepoNode
              ? `Repo Factory (:18400): ${latestRepoNode.point.decodeTokS.toFixed(1)} tok/s (${latestRepoNode.point.pct.toFixed(1)}%) @ I*=${latestRepoNode.normIntensity.toFixed(2)}`
              : 'Hollow markers = smoke probes · Solid markers = full model runs'}
          </span>
        </div>
      </div>

      {/* Parallel Repo Factory (Track B) Live Runs Ledger */}
      {(focusDim === 'repo_factory' || repoBench.series.length > 0) && (
        <div className="ck-card" style={{ borderLeft: '4px solid #0d9488' }} data-testid="repo-factory-benchmark-ledger">
          <div className="ck-card-title">
            <span>Parallel Repo Factory Benchmark Ledger (Live :18400 · Latest Verified Used When Idle)</span>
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
                  <th>Roofline %</th>
                  <th>Decode (x86 CPU)</th>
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
                        {pt.pct.toFixed(1)}%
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

      {/* Cycle-by-Cycle Throughput & TTFT Roofline Ledger */}
      <div className="ck-card" data-testid="benchmark-ledger-table">
        <div className="ck-card-title">
          <span>Verified Roofline Measurements Ledger (Throughput · TTFT · Normalized AI · Click Row to Focus)</span>
          <span className="ck-pill ck-pill-muted ck-mono">
            {bench?.measured_count ?? 0} measured · {roofGeom.inFlightCount} in flight
          </span>
        </div>

        <div style={{ overflowX: 'auto' }}>
          <table className="ck-table">
            <thead>
              <tr>
                <th>Generation</th>
                <th>Decode Throughput (Ramp)</th>
                <th>Decode I*</th>
                <th>Client TTFT (Ceiling)</th>
                <th>TTFT I*</th>
                <th>Guards (Mem / Parity)</th>
                <th>Cycle Driver</th>
                <th>Lab Report</th>
              </tr>
            </thead>
            <tbody>
              {series.length === 0 ? (
                <tr>
                  <td colSpan={8} style={{ textAlign: 'center', color: '#64748b', padding: 18 }}>
                    Awaiting Loop 1 sealed deliveries and Loop 2 Lab hardware reports (factory.lab-report/1).
                  </td>
                </tr>
              ) : (
                [...series].reverse().map((item) => {
                  const seriesIdx = item.cycle - 1;
                  const iInfo = intensityByCycle.get(item.cycle);
                  const rowCls =
                    item.status === 'live_peak'
                      ? 'winner-row'
                      : !item.guard_passed && item.measured
                        ? 'blocked-row'
                        : '';
                  const driverColor =
                    item.driver.loop === 'rsi'
                      ? '#7c3aed'
                      : !item.guard_passed && item.measured
                        ? '#dc2626'
                        : item.driver.loop === 'lab'
                          ? '#059669'
                          : '#2563eb';
                  return (
                    <tr
                      key={item.delivery_id ?? item.cycle}
                      className={rowCls}
                      style={{ cursor: 'pointer' }}
                      onClick={() => onSelectCycle(seriesIdx)}
                    >
                      <td>
                        <strong>{item.generation_label}</strong>{' '}
                        <span style={{ fontSize: 10.5, color: '#64748b' }}>· {item.tag}</span>
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 700, color: '#1d4ed8' }}>
                        {item.dimensions.decode.measured
                          ? `${item.dimensions.decode.raw_display} (${item.dimensions.decode.pct}%)`
                          : 'In Flight'}
                      </td>
                      <td className="ck-mono" style={{ color: '#475569' }}>
                        {iInfo?.decodeI !== undefined ? iInfo.decodeI.toFixed(2) : '—'}
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 700, color: '#6d28d9' }}>
                        {item.dimensions.ttft.measured
                          ? `${item.dimensions.ttft.raw_display} (${item.dimensions.ttft.pct}%)`
                          : 'In Flight'}
                      </td>
                      <td className="ck-mono" style={{ color: '#475569' }}>
                        {iInfo?.ttftI !== undefined ? iInfo.ttftI.toFixed(2) : '—'}
                      </td>
                      <td className="ck-mono" style={{ fontSize: 11 }}>
                        <span style={{ color: item.dimensions.mem.guard_failed ? '#dc2626' : '#0f172a' }}>
                          {item.dimensions.mem.measured ? item.dimensions.mem.raw_display : 'N/A'}
                        </span>
                        {' · '}
                        <strong style={{ color: item.dimensions.quality.guard_failed ? '#dc2626' : '#059669' }}>
                          {item.dimensions.quality.measured ? item.dimensions.quality.raw_display : 'N/A'}
                        </strong>
                      </td>
                      <td>
                        <span
                          className="ck-pill"
                          style={{
                            background: `${driverColor}18`,
                            color: driverColor,
                            borderColor: `${driverColor}44`,
                          }}
                        >
                          {item.driver.label}
                        </span>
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
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      {!hasMeasured && series.length > 0 && (
        <div className="ck-banner-notice">
          <span>
            {series.length} delivery cycle(s) are currently in flight. Roofline points appear automatically once Loop 2 Lab
            emits verified <code>factory.lab-report/1</code> receipts.
          </span>
        </div>
      )}
    </div>
  );
}
