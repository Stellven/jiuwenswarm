import { useMemo, useState } from 'react';
import { ExternalLink, FileCode2, FileText, TrendingUp, X } from 'lucide-react';
import { cockpitApi, type CdrWaveSummary } from './cockpitApi';
import {
  buildHillClimbTrajectory,
  type HardwareModelProfileSpec,
  type HillClimbRunPoint,
} from './cockpitModel';

interface HillClimbTrajectoryPanelProps {
  waves: CdrWaveSummary[];
  activeProfile: HardwareModelProfileSpec;
  continuousRunLabel: string;
  onStartContinuousRun?: () => void;
}

type XAxisMode = 'iteration' | 'deliveries';

function actionBadgeStyle(action: string): { bg: string; color: string; border: string; label: string } {
  const a = (action || '').toLowerCase();
  if (a === 'create') {
    return { bg: '#ecfdf5', color: '#047857', border: '#a7f3d0', label: 'create' };
  }
  if (a === 'replace') {
    return { bg: '#fffbeb', color: '#b45309', border: '#fde68a', label: 'replace' };
  }
  return { bg: '#eff6ff', color: '#1d4ed8', border: '#bfdbfe', label: 'upgrade' };
}

export function HillClimbTrajectoryPanel({
  waves,
  activeProfile,
  onStartContinuousRun,
  continuousRunLabel,
}: HillClimbTrajectoryPanelProps) {
  const [xAxisMode, setXAxisMode] = useState<XAxisMode>('iteration');
  const [selectedWaveId, setSelectedWaveId] = useState<string | null>(null);
  const [showUnmeasuredRuns, setShowUnmeasuredRuns] = useState(false);
  const [artifactModal, setArtifactModal] = useState<{
    waveId: string;
    filename: string;
    label: string;
    loading: boolean;
    content: string;
    error: string | null;
  } | null>(null);

  const trajectory = useMemo(
    () => buildHillClimbTrajectory(waves, activeProfile),
    [activeProfile, waves],
  );

  const measuredPoints = trajectory.measuredPoints;
  const allPoints = trajectory.points;
  const selectedPoint: HillClimbRunPoint | null = useMemo(() => {
    if (selectedWaveId) {
      const hit = allPoints.find((p) => p.waveId === selectedWaveId);
      if (hit) return hit;
    }
    return measuredPoints[measuredPoints.length - 1] ?? allPoints[allPoints.length - 1] ?? null;
  }, [allPoints, measuredPoints, selectedWaveId]);

  const handleInspectArtifact = async (waveId: string, filename: string, label: string) => {
    setArtifactModal({ waveId, filename, label, loading: true, content: '', error: null });
    try {
      const text = await cockpitApi.fetchWaveArtifactText(waveId, filename);
      setArtifactModal({ waveId, filename, label, loading: false, content: text, error: null });
    } catch (err) {
      setArtifactModal({
        waveId,
        filename,
        label,
        loading: false,
        content: '',
        error: err instanceof Error ? err.message : String(err),
      });
    }
  };

  if (allPoints.length === 0) {
    return null;
  }

  // SVG Geometry for Dual-Metric Hill-Climb Trajectory (Best Certified Decode tok/s + Memory-Constraint Pareto Gain)
  const svgW = 980;
  const svgH = 248;
  const pLeft = 64;
  const pRight = 906;
  const pTop = 28;
  const pBottom = 194;

  const plotPoints = allPoints;
  const decValues = plotPoints
    .map((p) => p.bestDecodeTokS)
    .filter((v): v is number => typeof v === 'number' && v > 0);
  const minDec = decValues.length > 0 ? Math.floor(Math.min(...decValues) * 0.88 / 20) * 20 : 0;
  const maxDec = decValues.length > 0 ? Math.ceil(Math.max(...decValues) * 1.12 / 20) * 20 : Math.round(activeProfile.defaultDecodeCeilingTokS);
  const safeMaxDec = Math.max(maxDec, minDec + 40);

  const capMib = activeProfile.memoryCapUnit === 'MiB' ? activeProfile.memoryCapValue : activeProfile.memoryCapValue * 1024;
  const memoryMaximum = Math.max(capMib, ...plotPoints.map((point) => point.bestVramMib ?? 0));
  const hasMemory = plotPoints.some((point) => point.bestVramMib !== null);
  const maxCumulDeliv = Math.max(1, ...plotPoints.map((p) => p.cumulativeDeliveries));
  const minCumulDeliv = Math.min(...plotPoints.map((p) => p.cumulativeDeliveries));

  const xAt = (pt: HillClimbRunPoint, idx: number, total: number) => {
    if (total <= 1) return (pLeft + pRight) / 2;
    if (xAxisMode === 'deliveries' && maxCumulDeliv > minCumulDeliv) {
      const frac = (pt.cumulativeDeliveries - minCumulDeliv) / (maxCumulDeliv - minCumulDeliv);
      return Number((pLeft + frac * (pRight - pLeft)).toFixed(1));
    }
    return Number((pLeft + (idx / (total - 1)) * (pRight - pLeft)).toFixed(1));
  };

  const yDecAt = (val: number) => {
    const frac = Math.max(0, Math.min(1, (val - minDec) / (safeMaxDec - minDec)));
    return Number((pBottom - frac * (pBottom - pTop)).toFixed(1));
  };

  const yVramAt = (vramMib: number) => {
    // Right Y-axis maps 0..capMib (lower VRAM = better Pareto memory headroom)
    const frac = Math.max(0, Math.min(1, vramMib / Math.max(1, memoryMaximum)));
    return Number((pBottom - frac * (pBottom - pTop)).toFixed(1));
  };

  const yTicks = [0, 0.25, 0.5, 0.75, 1].map((f) => Math.round(minDec + f * (safeMaxDec - minDec)));

  const measuredWithCoords = plotPoints
    .map((pt, idx) => ({
      pt,
      idx,
      cx: xAt(pt, idx, plotPoints.length),
      cyDec: pt.bestDecodeTokS !== null ? yDecAt(pt.bestDecodeTokS) : null,
      cyVram: pt.bestVramMib !== null ? yVramAt(pt.bestVramMib) : null,
    }));

  const decLinePts = measuredWithCoords.filter((x) => x.cyDec !== null);
  const metricPath = (axis: 'cyDec' | 'cyVram') => measuredWithCoords.map((point, index) => {
    if (point[axis] === null) return '';
    return `${index > 0 && measuredWithCoords[index - 1][axis] !== null ? 'L' : 'M'} ${point.cx} ${point[axis]}`;
  }).join(' ');
  const vramPath = metricPath('cyVram');

  const tickIndices = new Set<number>();
  const tickPositions: number[] = [];
  const tickPriority = [
    decLinePts.length - 1,
    0,
    decLinePts.findIndex(({ pt }) => pt.waveId === selectedPoint?.waveId),
    ...decLinePts.map((_, index) => index).filter((index) => index % Math.ceil(decLinePts.length / 8) === 0),
  ];
  for (const index of tickPriority) {
    const x = decLinePts[index]?.cx;
    if (x !== undefined && tickPositions.every((otherX) => Math.abs(otherX - x) >= 102)) {
      tickIndices.add(index);
      tickPositions.push(x);
    }
  }

  // De-cluttered milestone label indices (min 96px spacing)
  const labelIndices = new Set<number>();
  if (decLinePts.length > 0) {
    const labeledX: number[] = [];
    const candidates = [
      decLinePts.length - 1,
      0,
      ...decLinePts
        .map((item, i) => ({ item, i }))
        .filter(({ item, i }) => {
          if (i === 0 || i === decLinePts.length - 1) return false;
          if (selectedPoint && item.pt.waveId === selectedPoint.waveId) return true;
          return item.pt.deltaDecodeTokS !== null && Math.abs(item.pt.deltaDecodeTokS) >= 25;
        })
        .map(({ i }) => i),
    ];
    for (const i of candidates) {
      const cx = decLinePts[i]?.cx;
      if (typeof cx !== 'number') continue;
      if (labeledX.every((lx) => Math.abs(lx - cx) >= 145)) {
        labelIndices.add(i);
        labeledX.push(cx);
      }
    }
  }

  return (
    <div className="ck-card" style={{ borderLeft: '4px solid #059669', padding: '14px 16px' }} data-testid="hill-climb-trajectory-panel">
      {/* Header + Controls */}
      <div className="ck-card-title" style={{ marginBottom: 10, flexWrap: 'wrap', gap: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <TrendingUp size={15} style={{ color: '#059669' }} aria-hidden />
          <span>Multi-Run Hill-Climb Trajectory (Cross-Run Decode &amp; Memory Pareto Gain)</span>
          <span className="ck-pill ck-pill-l2 ck-mono" style={{ fontSize: 9.8 }}>
            {activeProfile.shortName} · {activeProfile.modelLabel.split(' ')[0]}
          </span>
          {trajectory.peakDecodeTokS !== null && (
            <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 9.8 }}>
              Peak {trajectory.peakDecodeTokS.toFixed(1)} tok/s
              {trajectory.totalDecodeGainTokS !== null && trajectory.totalDecodeGainTokS > 0
                ? ` (+${trajectory.totalDecodeGainTokS.toFixed(1)} tok/s)`
                : ''}
            </span>
          )}
          <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 9.8 }}>
            {allPoints.length} runs · {trajectory.totalCumulativeDeliveries} cumulative deliveries
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
          <span style={{ fontSize: 10.5, fontWeight: 700, color: '#64748b' }}>X-Axis:</span>
          <button
            type="button"
            className={`ck-sub-btn ${xAxisMode === 'iteration' ? 'on-l2' : ''}`}
            style={{ fontSize: 10.5, padding: '3px 9px' }}
            onClick={() => setXAxisMode('iteration')}
            data-testid="hillclimb-xaxis-iteration"
          >
            Iteration (Run 1 → {plotPoints.length})
          </button>
          <button
            type="button"
            className={`ck-sub-btn ${xAxisMode === 'deliveries' ? 'on-l2' : ''}`}
            style={{ fontSize: 10.5, padding: '3px 9px' }}
            onClick={() => setXAxisMode('deliveries')}
            data-testid="hillclimb-xaxis-deliveries"
          >
            Cumulative Deliveries ({trajectory.totalCumulativeDeliveries})
          </button>
          {onStartContinuousRun && (
            <button
              type="button"
              className="ck-btn ck-btn-l1"
              style={{ fontSize: 10.5, padding: '4px 10px' }}
              onClick={onStartContinuousRun}
              data-testid="factory-runs-hillclimb-continuous-run"
            >
              {continuousRunLabel}
            </button>
          )}
        </div>
      </div>

      <p className="ck-roofline-summary" id="hill-climb-series-summary" data-testid="factory-runs-hillclimb-summary">
        {measuredPoints.length ? `${measuredPoints.length} historical measured decode results` : 'Decode unavailable'}
        {' · '}{hasMemory ? 'Dashed line and purple dots show recorded peak memory. Gaps indicate unavailable values.'
          : 'Peak memory unavailable for this selection.'}
      </p>
      {(measuredPoints.length > 0 || hasMemory) && <svg
        viewBox={`0 0 ${svgW} ${svgH}`}
        width="100%"
        style={{ display: 'block' }}
        role="group" aria-label="Hill-climb decode and peak memory" aria-describedby="hill-climb-series-summary"
        xmlns="http://www.w3.org/2000/svg"
        data-testid="hill-climb-svg"
      >
        {/* Horizontal Grid + Left Y-axis (Best Certified Decode tok/s) */}
        {yTicks.map((tick) => {
          const y = yDecAt(tick);
          return (
            <g key={`hc-y-${tick}`}>
              <line x1={pLeft} y1={y} x2={pRight} y2={y} stroke="#e2e8f0" strokeDasharray="3,4" />
              <text
                x={pLeft - 8}
                y={y + 3.5}
                textAnchor="end"
                fill="#047857"
                fontSize="12.5"
                fontWeight="700"
                fontFamily="SF Mono,Menlo,monospace"
              >
                {tick}
              </text>
            </g>
          );
        })}

        {/* Right Y-axis ticks (Memory-Constraint VRAM MiB / Cap) */}
        {hasMemory && [0, 0.5, 1].map((frac) => {
          const val = Math.round(frac * memoryMaximum);
          const y = yVramAt(val);
          return (
            <text
              key={`hc-vram-${frac}`}
              x={pRight + 8}
              y={y + 3.5}
              textAnchor="start"
              fill="#7c3aed"
              fontSize="12.5"
              fontWeight="650"
              fontFamily="SF Mono,Menlo,monospace"
            >
              {val.toLocaleString()}
            </text>
          );
        })}

        {/* Axis Titles */}
        <text x={pLeft} y={14} fill="#047857" fontSize="12.5" fontWeight="800">
          Best recorded decode (tok/s)
        </text>
        {hasMemory && <text x={pRight} y={14} textAnchor="end" fill="#7c3aed" fontSize="12.5" fontWeight="750">
          Peak memory (MiB) · {capMib.toLocaleString()} MiB cap
        </text>}

        {decLinePts.length > 0 && <path d={metricPath('cyDec')} fill="none" stroke="#059669" strokeWidth="3" />}
        {hasMemory && (
          <path d={vramPath} data-testid="factory-runs-hillclimb-memory-envelope"
            fill="none" stroke="#7c3aed" strokeWidth="2" strokeDasharray="5,4" />
        )}
        {measuredWithCoords.filter((item) => item.cyVram !== null).map((item) => (
          <circle key={item.pt.waveId} cx={item.cx} cy={item.cyVram!} r="3.8" fill="#7c3aed" stroke="#ffffff">
            <title>{`${item.pt.label} · ${item.pt.bestVramMib?.toLocaleString()} MiB historical peak memory`}</title>
          </circle>
        ))}

        {/* Data Nodes */}
        {decLinePts.map((item, i) => {
          const isSelected = selectedPoint?.waveId === item.pt.waveId;
          const isPeak = item.pt.bestDecodeTokS === trajectory.peakDecodeTokS;
          const anchor = i === 0 ? 'start' : i === decLinePts.length - 1 ? 'end' : 'middle';
          const labelX = i === 0 ? Math.max(pLeft, item.cx - 4) : i === decLinePts.length - 1 ? Math.min(pRight, item.cx + 4) : item.cx;
          return (
            <g
              key={item.pt.waveId}
              style={{ cursor: 'pointer' }}
              role="button"
              tabIndex={0}
              aria-pressed={isSelected}
              aria-label={`${item.pt.label} · ${item.pt.bestDecodeTokS?.toFixed(2)} tok/s historical decode`}
              onClick={() => setSelectedWaveId(item.pt.waveId)}
              onKeyDown={(event) => {
                if (event.key === 'Enter' || event.key === ' ') {
                  event.preventDefault();
                  setSelectedWaveId(item.pt.waveId);
                }
              }}
            >
              <title>
                {`${item.pt.label} · ${item.pt.bestDecodeTokS?.toFixed(1) ?? '—'} tok/s (${
                  item.pt.deltaDecodeTokS !== null ? `${item.pt.deltaDecodeTokS >= 0 ? '+' : ''}${item.pt.deltaDecodeTokS.toFixed(1)} tok/s` : 'start'
                }) · Cumul. ${item.pt.cumulativeDeliveries} deliveries · Peak memory ${item.pt.bestVramMib === null ? 'unavailable' : `${item.pt.bestVramMib.toLocaleString()} MiB`}`}
              </title>
              {isSelected && <circle cx={item.cx} cy={item.cyDec!} r="11" fill="rgba(5,150,105,0.18)" />}
              <circle
                cx={item.cx}
                cy={item.cyDec!}
                r={isPeak || isSelected ? 6.5 : 4.8}
                fill={isPeak ? '#059669' : '#0d9488'}
                stroke="#ffffff"
                strokeWidth="2"
              />
              {labelIndices.has(i) && item.pt.bestDecodeTokS !== null && (
                <text
                  x={labelX}
                  y={item.cyDec! - 11}
                  textAnchor={anchor}
                  fill="#065f46"
                  fontSize="12.5"
                  fontWeight="800"
                  fontFamily="SF Mono,Menlo,monospace"
                >
                  {item.pt.bestDecodeTokS.toFixed(1)} tok/s
                  {item.pt.deltaDecodeTokS !== null && item.pt.deltaDecodeTokS > 0 ? ` (+${item.pt.deltaDecodeTokS.toFixed(0)})` : ''}
                </text>
              )}
              {tickIndices.has(i) && (
                <>
                  <text
                    x={item.cx}
                    y={pBottom + 17}
                    textAnchor={anchor}
                    fill={isSelected ? '#047857' : '#0f172a'}
                    fontSize="12.5"
                    fontWeight={isSelected ? 800 : 700}
                  >
                    {xAxisMode === 'deliveries' ? `${item.pt.cumulativeDeliveries} deliv` : item.pt.shortTag}
                  </text>
                  <text
                    x={item.cx}
                    y={pBottom + 30}
                    textAnchor={anchor}
                    fill="#64748b"
                    fontSize="12.5"
                    fontFamily="SF Mono,Menlo,monospace"
                  >
                    {xAxisMode === 'deliveries' ? item.pt.shortTag : `${item.pt.cumulativeDeliveries} cum.`}
                  </text>
                </>
              )}
            </g>
          );
        })}
      </svg>}

      {/* Cross-Run CC Selection (create / replace / upgrade), Delta & Clickable IR / Engineering Report Table */}
      <div style={{ marginTop: 10, overflowX: 'auto' }}>
        {allPoints.length > measuredPoints.length && measuredPoints.length > 0 && (
          <div style={{ display: 'flex', justifyContent: 'flex-end', marginBottom: 6 }}>
            <button
              type="button"
              className="ck-pill ck-pill-muted"
              data-testid="hill-climb-toggle-unmeasured"
              onClick={() => setShowUnmeasuredRuns((prev) => !prev)}
              style={{ cursor: 'pointer', fontSize: 10.5 }}
            >
              {showUnmeasuredRuns
                ? `Hide ${allPoints.length - measuredPoints.length} pending / unmeasured`
                : `Show ${allPoints.length - measuredPoints.length} pending / unmeasured`}
            </button>
          </div>
        )}
        <table className="ck-table" data-testid="hill-climb-runs-table">
          <thead>
            <tr>
              <th>Iteration / Run</th>
              <th>Cumul. Deliveries</th>
              <th>Best Certified Decode</th>
              <th>Delta Gained</th>
              <th>Memory Pareto</th>
              <th>Selected CCs (create / replace / upgrade)</th>
              <th>IR &amp; Engineering Report</th>
            </tr>
          </thead>
          <tbody>
            {(showUnmeasuredRuns || measuredPoints.length === 0 ? allPoints : measuredPoints).slice().reverse().map((pt) => {
              const isSelected = selectedPoint?.waveId === pt.waveId;
              return (
                <tr
                  key={pt.waveId}
                  onClick={() => setSelectedWaveId(pt.waveId)}
                  style={{
                    cursor: 'pointer',
                    background: isSelected ? 'rgba(5,150,105,0.07)' : undefined,
                  }}
                >
                  <td>
                    <div style={{ fontWeight: 750, color: '#0f172a', fontSize: 11.2 }}>
                      #{pt.iterationIndex} · {pt.waveId}
                    </div>
                    <div className="ck-mono" style={{ fontSize: 9.6, color: '#64748b' }}>
                      {pt.campaignGroup ? `${pt.campaignGroup} · ` : ''}
                      shape {pt.dimensionShape}
                      {pt.parentWinner ? ` · parent: ${pt.parentWinner.slice(0, 38)}` : ' · baseline'}
                    </div>
                  </td>
                  <td className="ck-mono" style={{ fontWeight: 700, color: '#334155', whiteSpace: 'nowrap' }}>
                    {pt.cumulativeDeliveries}
                    <span style={{ color: '#94a3b8', fontWeight: 500, fontSize: 9.8 }}> (+{pt.deliveriesStep})</span>
                  </td>
                  <td className="ck-mono" style={{ fontWeight: 800, color: pt.isMeasured ? '#047857' : '#94a3b8', whiteSpace: 'nowrap' }}>
                    {pt.bestDecodeTokS !== null ? (
                      <>
                        {pt.bestDecodeTokS.toFixed(1)} tok/s
                        {pt.bestSpeedupX !== null && (
                          <span style={{ color: '#2563eb', fontSize: 9.8, marginLeft: 5 }}>({pt.bestSpeedupX.toFixed(3)}×)</span>
                        )}
                      </>
                    ) : (
                      'Awaiting Lab'
                    )}
                  </td>
                  <td className="ck-mono" style={{ whiteSpace: 'nowrap', fontWeight: 750 }}>
                    {pt.deltaDecodeTokS !== null ? (
                      <span style={{ color: pt.deltaDecodeTokS > 0 ? '#059669' : pt.deltaDecodeTokS < 0 ? '#dc2626' : '#64748b' }}>
                        {pt.deltaDecodeTokS >= 0 ? '+' : ''}
                        {pt.deltaDecodeTokS.toFixed(1)} tok/s
                      </span>
                    ) : (
                      <span style={{ color: '#94a3b8' }}>—</span>
                    )}
                  </td>
                  <td className="ck-mono" style={{ whiteSpace: 'nowrap', fontSize: 10.4 }}>
                    {pt.bestVramMib !== null ? (
                      <div>
                        <span style={{ fontWeight: 700, color: '#0f172a' }}>{Math.round(pt.bestVramMib).toLocaleString()} MiB</span>
                        {pt.paretoVramGainMib !== null && pt.paretoVramGainMib !== 0 && (
                          <span
                            style={{
                              marginLeft: 5,
                              fontSize: 9.6,
                              fontWeight: 750,
                              color: pt.paretoVramGainMib > 0 ? '#7c3aed' : '#b45309',
                            }}
                          >
                            ({pt.paretoVramGainMib > 0 ? '-' : '+'}
                            {Math.abs(Math.round(pt.paretoVramGainMib)).toLocaleString()} MiB)
                          </span>
                        )}
                      </div>
                    ) : (
                      <span style={{ color: '#64748b' }}>Unmeasured</span>
                    )}
                  </td>
                  <td>
                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', maxWidth: 320 }}>
                      {pt.ccActions.length > 0 ? (
                        pt.ccActions.slice(0, 4).map((cc, idx) => {
                          const st = actionBadgeStyle(cc.action);
                          return (
                            <span
                              key={`${pt.waveId}-${cc.cc}-${idx}`}
                              title={`${cc.role}: ${cc.cc}@${cc.version} (${st.label})${cc.detail ? ` — ${cc.detail}` : ''}`}
                              style={{
                                display: 'inline-flex',
                                alignItems: 'center',
                                gap: 4,
                                padding: '2px 6px',
                                borderRadius: 5,
                                fontSize: 9.6,
                                fontWeight: 700,
                                background: st.bg,
                                color: st.color,
                                border: `1px solid ${st.border}`,
                                fontFamily: 'SF Mono,Menlo,monospace',
                              }}
                            >
                              <span style={{ textTransform: 'uppercase', fontSize: 8.6 }}>{st.label}</span>
                              <span>{cc.cc}</span>
                            </span>
                          );
                        })
                      ) : (
                        <span style={{ fontSize: 10, color: '#94a3b8' }}>stock / unreported</span>
                      )}
                    </div>
                  </td>
                  <td onClick={(e) => e.stopPropagation()}>
                    <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                      {pt.irArtifacts.slice(0, 3).map((art) => (
                        <button
                          key={`${pt.waveId}-${art.name}`}
                          type="button"
                          className="ck-src-btn"
                          style={{ fontSize: 9.6, padding: '2px 7px' }}
                          onClick={() => void handleInspectArtifact(pt.waveId, art.name, `${pt.waveId} · ${art.label}`)}
                          data-testid={`hillclimb-ir-${pt.waveId}-${art.name}`}
                        >
                          <FileCode2 size={10} aria-hidden />
                          <span>{art.label}</span>
                        </button>
                      ))}
                      {pt.reportArtifacts.slice(0, 2).map((rep) =>
                        rep.kind === 'html' ? (
                          <a
                            key={`${pt.waveId}-${rep.name}`}
                            href={cockpitApi.waveArtifactUrl(pt.waveId, rep.name)}
                            target="_blank"
                            rel="noreferrer"
                            className="ck-src-btn"
                            style={{ fontSize: 9.6, padding: '2px 7px', textDecoration: 'none', color: '#1d4ed8' }}
                            data-testid={`hillclimb-report-${pt.waveId}-${rep.name}`}
                          >
                            <ExternalLink size={10} aria-hidden />
                            <span>Report HTML</span>
                          </a>
                        ) : (
                          <button
                            key={`${pt.waveId}-${rep.name}`}
                            type="button"
                            className="ck-src-btn"
                            style={{ fontSize: 9.6, padding: '2px 7px' }}
                            onClick={() => void handleInspectArtifact(pt.waveId, rep.name, `${pt.waveId} · ${rep.name}`)}
                          >
                            <FileText size={10} aria-hidden />
                            <span>Report MD</span>
                          </button>
                        ),
                      )}
                      {pt.irArtifacts.length === 0 && pt.reportArtifacts.length === 0 && (
                        <span style={{ fontSize: 9.8, color: '#94a3b8' }}>—</span>
                      )}
                    </div>
                  </td>
                </tr>
              );
            })}
          </tbody>
        </table>
      </div>

      {/* Inline IR / Markdown Report Viewer Modal */}
      {artifactModal && (
        <div
          style={{
            marginTop: 12,
            border: '1px solid #cbd5e1',
            borderRadius: 10,
            background: '#f8fafc',
            padding: 12,
          }}
          data-testid="hillclimb-artifact-viewer"
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 8 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span style={{ fontWeight: 800, fontSize: 11.5, color: '#0f172a' }}>{artifactModal.label}</span>
              <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 9.6 }}>{artifactModal.filename}</span>
              <a
                href={cockpitApi.waveArtifactUrl(artifactModal.waveId, artifactModal.filename)}
                target="_blank"
                rel="noreferrer"
                style={{ fontSize: 10.5, color: '#2563eb', fontWeight: 700, textDecoration: 'none' }}
              >
                Open Raw ↗
              </a>
            </div>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ padding: '2px 8px', fontSize: 10.5 }}
              onClick={() => setArtifactModal(null)}
            >
              <X size={12} aria-hidden />
              <span>Close</span>
            </button>
          </div>
          {artifactModal.loading ? (
            <div style={{ fontSize: 11, color: '#64748b' }}>Loading artifact...</div>
          ) : artifactModal.error ? (
            <div style={{ fontSize: 11, color: '#dc2626' }}>Failed to load artifact: {artifactModal.error}</div>
          ) : (
            <pre
              className="ck-code-block"
              style={{ margin: 0, maxHeight: 280, overflow: 'auto', fontSize: 10.5, whiteSpace: 'pre-wrap' }}
            >
              {artifactModal.content.slice(0, 18000)}
            </pre>
          )}
        </div>
      )}
    </div>
  );
}
