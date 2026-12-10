import { useMemo, useState, type MouseEvent } from 'react';
import { FileText } from 'lucide-react';
import type {
  BenchmarkDimensionKey,
  CockpitSnapshot,
  LiveBenchmarkPoint,
} from './cockpitApi';
import {
  DIMENSION_META,
  DIMENSION_ORDER,
  ROOFLINE_DERIVATIONS,
  computeBenchmarkChartGeometry,
  formatRooflineSubstitution,
  rooflineYForPct,
  type CockpitArtifactKind,
} from './cockpitModel';
import {
  REPO_FACTORY_ROOFLINE_SPEC,
  REPO_FACTORY_ROOFLINE_TOK_S,
  computeRepoFactoryBenchmark,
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
  const [overlays, setOverlays] = useState<Record<BenchmarkDimensionKey, boolean>>({
    decode: true,
    ttft: true,
    mem: false,
    quality: false,
    p99: true,
  });
  const [repoFactoryOverlay, setRepoFactoryOverlay] = useState<boolean>(true);
  const [expandedRoofline, setExpandedRoofline] = useState<Record<BenchmarkDimensionKey | 'repo_factory', boolean>>({
    decode: false,
    ttft: false,
    mem: false,
    quality: false,
    p99: false,
    repo_factory: false,
  });
  const [hovered, setHovered] = useState<{
    point: LiveBenchmarkPoint;
    left: number;
    top: number;
  } | null>(null);

  const repoBench = useMemo(() => computeRepoFactoryBenchmark(trackBRuns), [trackBRuns]);
  const isRepoFocus = focusDim === 'repo_factory';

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

  const sparkFocusDim: 'all' | BenchmarkDimensionKey = isRepoFocus ? 'all' : focusDim;
  const { measuredCoords, inFlightSlots, allX } = useMemo(
    () => computeBenchmarkChartGeometry(series, sparkFocusDim),
    [series, sparkFocusDim],
  );

  const repoCoords = useMemo(() => {
    const pts = repoBench.series;
    if (pts.length === 0) return [];
    const n = pts.length;
    return pts.map((pt, idx) => {
      const x = n === 1 ? 640 : Math.round(135 + (idx / (n - 1)) * 965);
      const y = rooflineYForPct(pt.pct);
      return { x, y, val: pt.pct, point: pt };
    });
  }, [repoBench.series]);

  const areaPath = useMemo(() => {
    if (isRepoFocus) {
      if (repoCoords.length < 2) return '';
      const line = repoCoords.map((pt) => `${pt.x} ${pt.y}`).join(' L ');
      return `M ${line} L ${repoCoords[repoCoords.length - 1].x} 220 L ${repoCoords[0].x} 220 Z`;
    }
    if (measuredCoords.length < 2) return '';
    const line = measuredCoords.map((pt) => `${pt.x} ${pt.y}`).join(' L ');
    const lastX = measuredCoords[measuredCoords.length - 1].x;
    const firstX = measuredCoords[0].x;
    return `M ${line} L ${lastX} 220 L ${firstX} 220 Z`;
  }, [isRepoFocus, measuredCoords, repoCoords]);

  const latestCoord = isRepoFocus
    ? (repoCoords.length > 0 ? repoCoords[repoCoords.length - 1] : null)
    : (measuredCoords.length > 0 ? measuredCoords[measuredCoords.length - 1] : null);
  const latestHeadroom = latestCoord ? (100 - latestCoord.val).toFixed(1) : '—';

  const toggleOverlay = (key: BenchmarkDimensionKey) => {
    setOverlays((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const toggleRooflineCalc = (key: BenchmarkDimensionKey | 'repo_factory') => {
    setExpandedRoofline((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const handleNodeHover = (evt: MouseEvent<SVGGElement>, point: LiveBenchmarkPoint) => {
    const wrap = evt.currentTarget.closest('.ck-chart-wrap');
    if (!wrap) return;
    const rect = wrap.getBoundingClientRect();
    const left = Math.min(Math.max(12, rect.width - 260), Math.max(12, evt.clientX - rect.left + 14));
    const top = Math.max(8, evt.clientY - rect.top - 40);
    setHovered({ point, left, top });
  };

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-live-benchmarking">
      {/* 6 Comprehensive Product Roofline Scorecards (5 Spark GB10 + 6th Parallel Repo Factory) */}
      <div className="ck-kpi-grid-6" data-testid="benchmark-scorecards">
        {DIMENSION_ORDER.map((dimKey) => {
          const meta = DIMENSION_META[dimKey];
          const dim = activeScorecardPoint?.dimensions[dimKey] ?? scorecard?.dimensions[dimKey];
          const isFocus = focusDim === dimKey;
          const isMeasured = Boolean(dim?.measured && dim.pct !== null);
          const isFail = Boolean(dim?.guard_failed);
          const isExp = Boolean(expandedRoofline[dimKey]);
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
              <div className="ck-kpi-val" style={{ fontSize: 19.5, color: meta.color }}>
                {isMeasured && dim && dim.pct !== null ? `${dim.pct.toFixed(0)}%` : '—'}{' '}
                <span style={{ fontSize: 11, fontWeight: 650, color: '#64748b' }}>
                  ({dim?.raw_display ?? 'N/A (unmeasured)'})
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
                <span className="ck-kpi-sub" style={{ fontSize: 10 }}>
                  {meta.ceilingHint}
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

        {/* 6. Repo Factory (Parallel Track B · Standalone :18400 Live Metric) */}
        {(() => {
          const rf = repoBench.latest;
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
                <span>6. REPO FACTORY</span>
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
              <div className="ck-kpi-val" style={{ fontSize: 19.5, color: col }}>
                {rf ? `${rf.pct.toFixed(0)}%` : '—'}{' '}
                <span style={{ fontSize: 11, fontWeight: 650, color: '#64748b' }}>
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
                <span className="ck-kpi-sub" style={{ fontSize: 10 }}>
                  Roofline: {REPO_FACTORY_ROOFLINE_TOK_S.toFixed(1)} tok/s x86 DDR5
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

      {/* Expandable Roofline Derivation Panel for 6. Repo Factory */}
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
                {REPO_FACTORY_ROOFLINE_SPEC.label}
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

          <div className="ck-roof-grid">
            <div className="ck-roof-box">
              <div className="ck-roof-box-h">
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
              <div className="ck-roof-box-h">
                <span>2. Step-by-Step Roofline Arithmetic</span>
                <span className="ck-mono" style={{ color: '#b45309' }}>100% Optimal Limit</span>
              </div>
              <pre className="ck-code-block" style={{ margin: 0, fontSize: 10.6 }}>
                {REPO_FACTORY_ROOFLINE_SPEC.formula}
              </pre>
            </div>

            <div className="ck-roof-box">
              <div className="ck-roof-box-h">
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
                      <span className="ck-mono">{repoBench.latest.ttftMs !== null ? `${repoBench.latest.ttftMs} ms` : 'N/A'}</span> ·
                      KV-Cartridge{' '}
                      <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                        {repoBench.latest.cartridgeSpeedup !== null ? `${repoBench.latest.cartridgeSpeedup.toFixed(2)}×` : 'N/A'}
                      </span>{' '}
                      · Peak RSS{' '}
                      <span className="ck-mono">
                        {repoBench.latest.peakRssGib !== null ? `${repoBench.latest.peakRssGib.toFixed(2)} GiB` : 'N/A'}
                      </span>{' '}
                      · Parity <span className="ck-mono">{repoBench.latest.parity}</span>
                    </div>
                    <div style={{ marginTop: 4 }}>
                      <strong>Why not 100% yet?</strong> Remaining {(100 - repoBench.latest.pct).toFixed(1)}% headroom reflects CPU
                      cache-line fetch overhead, OpenMP barrier sync across {repoBench.latest.threads} threads, and Q4_K dequantization
                      ALU cycles on {repoBench.latest.cpuModel}.
                    </div>
                  </>
                ) : (
                  <div>
                    No completed Track B run found on <code>{trackBApiBase ?? ':18400'}</code> yet. Launch a run in the Track B tab
                    and the latest verified report will appear here automatically.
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

      {/* Full-Width Expandable 3-Column Roofline Physical Derivation Panels */}
      {DIMENSION_ORDER.filter((k) => expandedRoofline[k]).map((dimKey) => {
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
                {sub.isPendingSeam && (
                  <span className="ck-pill ck-pill-amber" style={{ fontSize: 9.5 }}>
                    Pending Backend Metric Seam
                  </span>
                )}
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
              {/* Column 1: Hardware & Workload Physical Inputs */}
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

              {/* Column 2: Step-by-Step Roofline Arithmetic */}
              <div className="ck-roof-box">
                <div className="ck-roof-box-title" style={{ color: spec.color }}>
                  <span>2. Step-by-Step Roofline Arithmetic</span>
                  <span className="ck-pill ck-pill-amber" style={{ fontSize: 9, padding: '1px 6px' }}>
                    100% Optimal Limit
                  </span>
                </div>
                <div className="ck-roof-formula">{spec.formulaBlock}</div>
              </div>

              {/* Column 3: Live Substitution & Manager Q&A */}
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

      {/* Full-Width Live Benchmarking vs. 100% Roofline Chart */}
      <div className="ck-card" style={{ padding: '14px 18px' }} data-testid="live-roofline-chart-card">
        <div className="ck-card-title" style={{ marginBottom: 8, flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 7, flexWrap: 'wrap' }}>
            <span>Holistic Live Benchmarking vs. 100% Roofline</span>
            <span className="ck-pill ck-pill-bench">
              {focusDim === 'all'
                ? 'All-Product Composite'
                : focusDim === 'repo_factory'
                  ? 'REPO FACTORY (x86_64 CPU)'
                  : DIMENSION_META[focusDim].title}
            </span>
            <span
              className={`ck-pill ${
                isRepoFocus
                  ? repoBench.measured
                    ? 'ck-pill-l2'
                    : 'ck-pill-amber'
                  : bench?.source === 'lab_measurement_index' || hasMeasured
                    ? 'ck-pill-l2'
                    : 'ck-pill-amber'
              }`}
              style={{ fontSize: 9.5 }}
            >
              {isRepoFocus
                ? repoBench.measured
                  ? `${trackBApiBase ?? ':18400'}/api/v1/runs (${repoBench.completedCount} verified)`
                  : 'Track B :18400 standby'
                : bench?.source === 'lab_measurement_index'
                  ? ':19220/v1/measurements (measured)'
                  : hasMeasured
                    ? 'Source: Lab report.json'
                    : 'Pending Lab Seam'}
            </span>
          </div>

          <div style={{ display: 'flex', gap: 5, alignItems: 'center', flexWrap: 'wrap' }}>
            {focusDim === 'all' ? (
              <>
                {DIMENSION_ORDER.map((key) => {
                  const meta = DIMENSION_META[key];
                  const isOn = overlays[key];
                  return (
                    <button
                      key={key}
                      type="button"
                      className={`ck-metric-toggle ${isOn ? 'on' : ''}`}
                      style={isOn ? { background: meta.color } : undefined}
                      onClick={() => toggleOverlay(key)}
                      data-testid={`overlay-toggle-${key}`}
                    >
                      {isOn ? '✓' : '+'} {meta.shortLabel}
                    </button>
                  );
                })}
                <button
                  type="button"
                  className={`ck-metric-toggle ${repoFactoryOverlay ? 'on' : ''}`}
                  style={repoFactoryOverlay ? { background: REPO_FACTORY_ROOFLINE_SPEC.color } : undefined}
                  onClick={() => setRepoFactoryOverlay((v) => !v)}
                  data-testid="overlay-toggle-repo_factory"
                >
                  {repoFactoryOverlay ? '✓' : '+'} Repo Factory
                </button>
              </>
            ) : (
              <button
                type="button"
                className="ck-btn ck-btn-ghost"
                style={{ padding: '4px 10px', fontSize: 11 }}
                onClick={() => onChangeFocusDim('all')}
              >
                ← Back to All-Product Composite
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

        <div className="ck-chart-wrap">
          {hovered && (
            <div
              className="ck-chart-tooltip"
              style={{ left: hovered.left, top: hovered.top }}
              data-testid="benchmark-chart-tooltip"
            >
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6 }}>
                <strong style={{ fontSize: 12.5 }}>
                  {hovered.point.generation_label} · {hovered.point.tag}
                </strong>
                <span
                  className="ck-mono"
                  style={{ color: hovered.point.guard_passed ? '#34d399' : '#f87171', fontWeight: 800 }}
                >
                  {hovered.point.composite_pct !== null ? `${hovered.point.composite_pct.toFixed(1)}% Roof` : '—'}
                </span>
              </div>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr auto', gap: '3px 12px', fontSize: 10.8, color: '#cbd5e1' }}>
                {DIMENSION_ORDER.map((k) => {
                  const d = hovered.point.dimensions[k];
                  return (
                    <div key={k} style={{ display: 'contents' }}>
                      <span>{DIMENSION_META[k].shortLabel}:</span>
                      <span className="ck-mono" style={{ color: d.guard_failed ? '#f87171' : '#e2e8f0' }}>
                        {d.measured ? `${d.raw_display} (${d.pct}%)` : 'N/A'}
                      </span>
                    </div>
                  );
                })}
              </div>
              <div
                style={{
                  marginTop: 6,
                  paddingTop: 6,
                  borderTop: '1px solid rgba(148,163,184,0.25)',
                  fontSize: 10,
                  color: '#94a3b8',
                }}
              >
                {hovered.point.driver.label}
              </div>
            </div>
          )}

          <svg viewBox="0 0 1260 258" width="100%" style={{ maxHeight: 312 }} xmlns="http://www.w3.org/2000/svg">
            <defs>
              <linearGradient id="ck-b-area" x1="0%" y1="0%" x2="0%" y2="100%">
                <stop offset="0%" stopColor="#10b981" stopOpacity="0.22" />
                <stop offset="100%" stopColor="#10b981" stopOpacity="0.01" />
              </linearGradient>
              <linearGradient id="ck-b-headroom" x1="0%" y1="0%" x2="0%" y2="100%">
                <stop offset="0%" stopColor="#f59e0b" stopOpacity="0.18" />
                <stop offset="100%" stopColor="#f59e0b" stopOpacity="0.02" />
              </linearGradient>
            </defs>

            {/* Remaining Headroom Shaded Band */}
            {latestCoord && (
              <rect x="64" y="28" width="1172" height={Math.max(0, latestCoord.y - 28)} fill="url(#ck-b-headroom)" />
            )}

            {/* Horizontal Grid Lines: 100%, 85%, 70%, 55%, 40% */}
            {[100, 85, 70, 55, 40].map((pct) => {
              const y = rooflineYForPct(pct);
              return (
                <g key={pct}>
                  <line
                    x1="64"
                    y1={y}
                    x2="1236"
                    y2={y}
                    stroke={pct === 100 ? '#d97706' : pct === 40 ? '#cbd5e1' : '#f1f5f9'}
                    strokeWidth={pct === 100 ? 2.6 : 1}
                    strokeDasharray={pct === 100 ? '9,5' : undefined}
                  />
                  <text
                    x="54"
                    y={y + 4}
                    textAnchor="end"
                    fill={pct === 100 ? '#b45309' : '#64748b'}
                    fontSize={pct === 100 ? 11 : 10}
                    fontWeight={pct === 100 ? 800 : 600}
                    fontFamily="SF Mono,Menlo,monospace"
                  >
                    {pct}%
                  </text>
                </g>
              );
            })}

            {/* Roofline Ceiling Pill */}
            <rect x="74" y="5" width="440" height="20" rx="5" fill="#fffbeb" stroke="#fcd34d" strokeWidth="1.2" />
            <text x="294" y="18.5" textAnchor="middle" fill="#b45309" fontSize="10" fontWeight="800">
              THEORETICAL ROOFLINE · 100% MAXIMUM POSSIBLE (Hardware + SLA Ceiling)
            </text>

            {/* Sub-Metric Overlays (All-Product Composite mode only) */}
            {focusDim === 'all' &&
              DIMENSION_ORDER.filter((k) => overlays[k]).map((dimKey) => {
                const pts = series
                  .map((pt, idx) => {
                    const score = pt.measured ? pt.dimensions[dimKey]?.pct : null;
                    return score !== null && score !== undefined ? `${allX[idx]} ${rooflineYForPct(score)}` : null;
                  })
                  .filter((v): v is string => Boolean(v));
                if (pts.length < 2) return null;
                const meta = DIMENSION_META[dimKey];
                return (
                  <path
                    key={dimKey}
                    d={`M ${pts.join(' L ')}`}
                    fill="none"
                    stroke={meta.color}
                    strokeWidth="1.7"
                    strokeDasharray={meta.dash}
                    opacity="0.68"
                  />
                );
              })}

            {/* Repo Factory Latest Reference Line Overlay (All-Product Composite mode) */}
            {focusDim === 'all' && repoFactoryOverlay && repoBench.latest && (() => {
              const ry = rooflineYForPct(repoBench.latest.pct);
              return (
                <g data-testid="repo-factory-overlay-line">
                  <line
                    x1="64"
                    y1={ry}
                    x2="1236"
                    y2={ry}
                    stroke={REPO_FACTORY_ROOFLINE_SPEC.color}
                    strokeWidth="2"
                    strokeDasharray="7,4"
                    opacity="0.88"
                  />
                  <rect
                    x="74"
                    y={Math.max(32, ry - 18)}
                    width="246"
                    height="17"
                    rx="8.5"
                    fill="#f0fdfa"
                    stroke="#5eead4"
                    strokeWidth="1.2"
                  />
                  <text
                    x="84"
                    y={Math.max(43.5, ry - 6.5)}
                    fill="#0f766e"
                    fontSize="9.4"
                    fontWeight="800"
                    fontFamily="SF Mono,Menlo,monospace"
                  >
                    REPO FACTORY · {repoBench.latest.pct.toFixed(1)}% ({repoBench.latest.decodeTokS.toFixed(1)} tok/s)
                  </text>
                </g>
              );
            })()}

            {/* Area Fill & Color-Coded Segments */}
            {areaPath && <path d={areaPath} fill="url(#ck-b-area)" />}
            {isRepoFocus
              ? repoCoords.slice(1).map((b, idx) => {
                  const a = repoCoords[idx];
                  const isDip = b.val < a.val || !b.point.guardPassed;
                  return (
                    <path
                      key={`rf-${a.point.runId}-${b.point.runId}`}
                      d={`M ${a.x} ${a.y} L ${b.x} ${b.y}`}
                      fill="none"
                      stroke={isDip ? '#dc2626' : REPO_FACTORY_ROOFLINE_SPEC.color}
                      strokeWidth="3.6"
                      strokeDasharray={isDip ? '6,3' : undefined}
                    />
                  );
                })
              : measuredCoords.slice(1).map((b, idx) => {
                  const a = measuredCoords[idx];
                  const isDip = b.val < a.val || !b.point.guard_passed;
                  return (
                    <path
                      key={`${a.point.cycle}-${b.point.cycle}`}
                      d={`M ${a.x} ${a.y} L ${b.x} ${b.y}`}
                      fill="none"
                      stroke={isDip ? '#dc2626' : '#059669'}
                      strokeWidth="3.6"
                      strokeDasharray={isDip ? '6,3' : undefined}
                    />
                  );
                })}

            {/* Measured Data Nodes */}
            {isRepoFocus
              ? repoCoords.map((coord, i) => {
                  const isLatest = i === repoCoords.length - 1;
                  const col = !coord.point.guardPassed ? '#dc2626' : REPO_FACTORY_ROOFLINE_SPEC.color;
                  return (
                    <g
                      key={coord.point.runId}
                      style={{ cursor: onOpenTrackB ? 'pointer' : 'default' }}
                      onClick={() => onOpenTrackB?.()}
                    >
                      {isLatest && (
                        <circle cx={coord.x} cy={coord.y} r="14" fill="rgba(13,148,136,0.22)">
                          <animate attributeName="r" values="10;17;10" dur="1.8s" repeatCount="indefinite" />
                          <animate attributeName="opacity" values="0.6;0.1;0.6" dur="1.8s" repeatCount="indefinite" />
                        </circle>
                      )}
                      <circle cx={coord.x} cy={coord.y} r={isLatest ? 7.5 : 6.2} fill={col} stroke="#ffffff" strokeWidth="2.2" />
                      <text
                        className="ck-chart-label-halo"
                        x={coord.x}
                        y={coord.y - 13}
                        textAnchor="middle"
                        fill={col}
                        fontSize="10.8"
                        fontWeight="800"
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {coord.val.toFixed(1)}% ({coord.point.decodeTokS.toFixed(1)} tok/s)
                      </text>
                      <text
                        x={coord.x}
                        y="242"
                        textAnchor="middle"
                        fill="#0f766e"
                        fontSize="10.2"
                        fontWeight={isLatest ? 800 : 700}
                      >
                        {coord.point.label} · {coord.point.runId}
                      </text>
                    </g>
                  );
                })
              : measuredCoords.map((coord, i) => {
                  const isLatest = i === measuredCoords.length - 1;
                  const isDip = !coord.point.guard_passed || coord.point.status === 'regression_dip';
                  const col = isDip ? '#dc2626' : isLatest ? '#059669' : i === 0 ? '#64748b' : '#2563eb';
                  return (
                    <g
                      key={coord.point.cycle}
                      style={{ cursor: 'pointer' }}
                      onMouseEnter={(e) => handleNodeHover(e, coord.point)}
                      onMouseLeave={() => setHovered(null)}
                      onClick={() => onSelectCycle(coord.seriesIndex)}
                    >
                      {isLatest && (
                        <circle cx={coord.x} cy={coord.y} r="14" fill="rgba(16,185,129,0.24)">
                          <animate attributeName="r" values="10;17;10" dur="1.8s" repeatCount="indefinite" />
                          <animate attributeName="opacity" values="0.6;0.1;0.6" dur="1.8s" repeatCount="indefinite" />
                        </circle>
                      )}
                      <circle cx={coord.x} cy={coord.y} r={isLatest ? 7.5 : 6.2} fill={col} stroke="#ffffff" strokeWidth="2.2" />
                      <text
                        className="ck-chart-label-halo"
                        x={coord.x}
                        y={isDip ? coord.y + 21 : coord.y - 13}
                        textAnchor="middle"
                        fill={col}
                        fontSize="10.8"
                        fontWeight="800"
                        fontFamily="SF Mono,Menlo,monospace"
                      >
                        {coord.val.toFixed(1)}%{isDip ? ' ↓' : i > 0 ? ' ↑' : ''}
                      </text>
                      <text
                        x={coord.x}
                        y="242"
                        textAnchor="middle"
                        fill={isLatest ? '#047857' : isDip ? '#dc2626' : '#475569'}
                        fontSize="10.2"
                        fontWeight={isLatest ? 800 : 700}
                      >
                        {coord.point.generation_label} · {coord.point.tag}
                      </text>
                    </g>
                  );
                })}

            {/* In-Flight Unmeasured Marker (Honest: Never Fabricates Score) */}
            {!isRepoFocus && inFlightSlots.map(({ x, point }) => (
              <g key={`inflight-${point.cycle}`}>
                <line x1={x} y1="32" x2={x} y2="220" stroke="#93c5fd" strokeWidth="1.5" strokeDasharray="4,4" />
                <rect
                  x={Math.min(1040, Math.max(72, x - 92))}
                  y="114"
                  width="184"
                  height="24"
                  rx="12"
                  fill="#eff6ff"
                  stroke="#60a5fa"
                  strokeWidth="1.4"
                />
                <text
                  x={Math.min(1132, Math.max(164, x))}
                  y="129.5"
                  textAnchor="middle"
                  fill="#1d4ed8"
                  fontSize="9.6"
                  fontWeight="800"
                >
                  {point.generation_label} · Awaiting Lab Verdict
                </text>
                <text x={x} y="242" textAnchor="middle" fill="#2563eb" fontSize="10" fontWeight="750">
                  {point.generation_label} · In Flight
                </text>
              </g>
            ))}

            {/* Vertical Headroom Gap Bracket */}
            {latestCoord && (
              <g>
                <line
                  x1={Math.min(1152, latestCoord.x + 22)}
                  y1="29"
                  x2={Math.min(1152, latestCoord.x + 22)}
                  y2={latestCoord.y}
                  stroke="#d97706"
                  strokeWidth="2"
                />
                <line
                  x1={Math.min(1152, latestCoord.x + 22) - 5}
                  y1="29"
                  x2={Math.min(1152, latestCoord.x + 22) + 5}
                  y2="29"
                  stroke="#d97706"
                  strokeWidth="1.8"
                />
                <line
                  x1={Math.min(1152, latestCoord.x + 22) - 5}
                  y1={latestCoord.y}
                  x2={Math.min(1152, latestCoord.x + 22) + 5}
                  y2={latestCoord.y}
                  stroke="#d97706"
                  strokeWidth="1.8"
                />
                <rect
                  x={Math.min(1162, latestCoord.x + 32)}
                  y={Math.max(30, (29 + latestCoord.y) / 2 - 10)}
                  width="74"
                  height="20"
                  rx="5"
                  fill="#fffbeb"
                  stroke="#fcd34d"
                />
                <text
                  x={Math.min(1199, latestCoord.x + 69)}
                  y={Math.max(43.5, (29 + latestCoord.y) / 2 + 3.5)}
                  textAnchor="middle"
                  fill="#b45309"
                  fontSize="9.5"
                  fontWeight="800"
                  fontFamily="SF Mono,Menlo,monospace"
                >
                  {latestHeadroom}% gap
                </text>
              </g>
            )}

            {/* Honest Empty State when zero runs exist */}
            {((!isRepoFocus && series.length === 0) || (isRepoFocus && repoCoords.length === 0)) && (
              <text x="650" y="132" textAnchor="middle" fill="#64748b" fontSize="13" fontWeight="650">
                {isRepoFocus
                  ? 'No completed Repo Factory runs on :18400 yet — launch a Track B run to populate this Roofline series.'
                  : 'No Lab-verified benchmark reports in snapshot yet — chart populates automatically when Loop 2 Lab reports land.'}
              </text>
            )}
          </svg>
        </div>
      </div>

      {/* Parallel Repo Factory (Track B) Live Runs Ledger */}
      {(isRepoFocus || repoBench.series.length > 0) && (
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
                  <th>Headroom</th>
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
                    <td colSpan={9} style={{ textAlign: 'center', color: '#64748b', padding: 14 }}>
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
                      <td className="ck-mono" style={{ color: '#b45309' }}>{(100 - pt.pct).toFixed(1)}%</td>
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

      {/* Cycle-by-Cycle All-Product Benchmark Ledger */}
      <div className="ck-card" data-testid="benchmark-ledger-table">
        <div className="ck-card-title">
          <span>Cycle-by-Cycle All-Product Benchmark Ledger (Reused Lab Reports · Click Any Row to Inspect)</span>
          <span className="ck-pill ck-pill-muted ck-mono">
            {bench?.measured_count ?? 0} measured · {bench?.in_flight_count ?? 0} in flight
          </span>
        </div>

        <div style={{ overflowX: 'auto' }}>
          <table className="ck-table">
            <thead>
              <tr>
                <th>Generation</th>
                <th>All-Product Roofline</th>
                <th>Headroom</th>
                <th>Decode</th>
                <th>TTFT</th>
                <th>Peak Mem</th>
                <th>Quality</th>
                <th>P99 Stability</th>
                <th>Cycle Driver</th>
                <th>Lab Report</th>
              </tr>
            </thead>
            <tbody>
              {series.length === 0 ? (
                <tr>
                  <td colSpan={10} style={{ textAlign: 'center', color: '#64748b', padding: 18 }}>
                    Awaiting Loop 1 sealed deliveries and Loop 2 Lab hardware reports (factory.lab-report/1).
                  </td>
                </tr>
              ) : (
                [...series].reverse().map((item) => {
                  const seriesIdx = item.cycle - 1;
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
                      <td>
                        <strong
                          className="ck-mono"
                          style={{
                            color: !item.measured ? '#64748b' : !item.guard_passed ? '#dc2626' : '#047857',
                          }}
                        >
                          {item.composite_pct !== null ? `${item.composite_pct.toFixed(1)}%` : 'In Flight'}
                        </strong>
                      </td>
                      <td className="ck-mono" style={{ color: '#b45309' }}>
                        {item.headroom_pct !== null ? `${item.headroom_pct.toFixed(1)}%` : '—'}
                      </td>
                      <td className="ck-mono">
                        {item.dimensions.decode.measured
                          ? `${item.dimensions.decode.raw_display} (${item.dimensions.decode.pct}%)`
                          : 'N/A'}
                      </td>
                      <td className="ck-mono">
                        {item.dimensions.ttft.measured
                          ? `${item.dimensions.ttft.raw_display} (${item.dimensions.ttft.pct}%)`
                          : 'N/A'}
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
                        <strong style={{ color: item.dimensions.quality.guard_failed ? '#dc2626' : '#059669' }}>
                          {item.dimensions.quality.measured ? item.dimensions.quality.raw_display : 'N/A'}
                        </strong>
                      </td>
                      <td className="ck-mono">
                        {item.dimensions.p99.measured
                          ? `${item.dimensions.p99.raw_display} (${item.dimensions.p99.pct}%)`
                          : 'N/A'}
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
            {series.length} delivery cycle(s) are currently in flight. Roofline scores appear automatically once Loop 2 Lab
            emits verified <code>factory.lab-report/1</code> receipts.
          </span>
        </div>
      )}
    </div>
  );
}
