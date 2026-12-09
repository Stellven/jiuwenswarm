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

interface LiveBenchmarkingPageProps {
  snapshot: CockpitSnapshot | null;
  focusDim: 'all' | BenchmarkDimensionKey;
  selectedCycleIndex: number | null;
  onChangeFocusDim: (dim: 'all' | BenchmarkDimensionKey) => void;
  onSelectCycle: (seriesIdx: number) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
}

export function LiveBenchmarkingPage({
  snapshot,
  focusDim,
  selectedCycleIndex,
  onChangeFocusDim,
  onSelectCycle,
  onOpenArtifact,
}: LiveBenchmarkingPageProps) {
  const [overlays, setOverlays] = useState<Record<BenchmarkDimensionKey, boolean>>({
    decode: true,
    ttft: true,
    mem: false,
    quality: false,
    p99: true,
  });
  const [expandedRoofline, setExpandedRoofline] = useState<Record<BenchmarkDimensionKey, boolean>>({
    decode: false,
    ttft: false,
    mem: false,
    quality: false,
    p99: false,
  });
  const [hovered, setHovered] = useState<{
    point: LiveBenchmarkPoint;
    left: number;
    top: number;
  } | null>(null);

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

  const { measuredCoords, inFlightSlots, allX } = useMemo(
    () => computeBenchmarkChartGeometry(series, focusDim),
    [series, focusDim],
  );

  const areaPath = useMemo(() => {
    if (measuredCoords.length < 2) return '';
    const line = measuredCoords.map((pt) => `${pt.x} ${pt.y}`).join(' L ');
    const lastX = measuredCoords[measuredCoords.length - 1].x;
    const firstX = measuredCoords[0].x;
    return `M ${line} L ${lastX} 220 L ${firstX} 220 Z`;
  }, [measuredCoords]);

  const latestCoord = measuredCoords.length > 0 ? measuredCoords[measuredCoords.length - 1] : null;
  const latestHeadroom = latestCoord ? (100 - latestCoord.val).toFixed(1) : '—';

  const toggleOverlay = (key: BenchmarkDimensionKey) => {
    setOverlays((prev) => ({ ...prev, [key]: !prev[key] }));
  };

  const toggleRooflineCalc = (key: BenchmarkDimensionKey) => {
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
      {/* 5 Comprehensive Product Roofline Scorecards */}
      <div className="ck-kpi-grid-5" data-testid="benchmark-scorecards">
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
      </div>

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
              {focusDim === 'all' ? 'All-Product Composite' : DIMENSION_META[focusDim].title}
            </span>
            <span
              className={`ck-pill ${bench?.source === 'lab_measurement_index' || hasMeasured ? 'ck-pill-l2' : 'ck-pill-amber'}`}
              style={{ fontSize: 9.5 }}
            >
              {bench?.source === 'lab_measurement_index'
                ? ':19220/v1/measurements (measured)'
                : hasMeasured
                  ? 'Source: Lab report.json'
                  : 'Pending Lab Seam'}
            </span>
          </div>

          <div style={{ display: 'flex', gap: 5, alignItems: 'center', flexWrap: 'wrap' }}>
            {focusDim === 'all' ? (
              DIMENSION_ORDER.map((key) => {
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
              })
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

            {/* Area Fill & Color-Coded Segments */}
            {areaPath && <path d={areaPath} fill="url(#ck-b-area)" />}
            {measuredCoords.slice(1).map((b, idx) => {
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
            {measuredCoords.map((coord, i) => {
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
            {inFlightSlots.map(({ x, point }) => (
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
            {series.length === 0 && (
              <text x="650" y="132" textAnchor="middle" fill="#64748b" fontSize="13" fontWeight="650">
                No Lab-verified benchmark reports in snapshot yet — chart populates automatically when Loop 2 Lab reports land.
              </text>
            )}
          </svg>
        </div>
      </div>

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
