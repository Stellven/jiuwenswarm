import { useEffect, useMemo, useState } from 'react';
import { cockpitApi, type CdrWaveCandidate, type CdrWaveSummary, type CdrWavesPayload } from './cockpitApi';
import { candidateDecodeLabel, clientTtftValue, formatHumanWaveLabel, matchesBenchmarkScope, scopedWaveCandidates, type HardwareModelProfileSpec } from './cockpitModel';

const CANDIDATES_PAGE_SIZE = 50;

const screenLabels: Record<string, string> = {
  duplicate_runtime: 'Duplicate configuration',
  screen_failed: 'Screen mismatch',
  screen_error: 'Screen incomplete',
  screened_out: 'Outside shortlist',
  tier1_only: 'Tier 1 passed · outside Top 4',
  quality_pending: 'Quality check pending',
  certified: 'Screen passed',
  validation_failed: 'Screen passed',
};

interface CdrWaveCarryoverPanelProps {
  cdrWaves?: CdrWavesPayload | null;
  activeProfile: HardwareModelProfileSpec;
  onJumpToIntake?: (parentWinner: string) => void;
}

export function CdrWaveCarryoverPanel({
  cdrWaves,
  activeProfile,
  onJumpToIntake,
}: CdrWaveCarryoverPanelProps) {
  const waves = useMemo(
    () => (cdrWaves?.waves ?? []).filter((wave) => matchesBenchmarkScope(wave, activeProfile)),
    [cdrWaves?.waves, activeProfile],
  );
  const candidatesByWave = useMemo(
    () => new Map(waves.map((wave) => [wave.wave_id, scopedWaveCandidates(wave, activeProfile)])),
    [waves, activeProfile],
  );
  const progression = (cdrWaves?.carryover_progression ?? []).filter((step) => candidatesByWave.has(step.wave_id));
  const [selectedWaveId, setSelectedWaveId] = useState<string | null>(null);
  const [showPruned, setShowPruned] = useState<boolean>(true);
  const [candOffset, setCandOffset] = useState<number>(0);
  const [pagedCandidates, setPagedCandidates] = useState<CdrWaveCandidate[] | null>(null);
  const [pagedCandTotal, setPagedCandTotal] = useState<number | null>(null);
  const [candLoading, setCandLoading] = useState<boolean>(false);

  const activeWave: CdrWaveSummary | null = useMemo(() => {
    if (waves.length === 0) return null;
    if (selectedWaveId) {
      const hit = waves.find((w) => w.wave_id === selectedWaveId);
      if (hit) return hit;
    }
    return waves[waves.length - 1];
  }, [selectedWaveId, waves]);

  const activeWaveId = activeWave?.wave_id ?? null;
  const activeWaveTotal = activeWave?.total_candidates ?? 0;
  const activeWavePreviewLen = activeWave ? (candidatesByWave.get(activeWave.wave_id) ?? []).length : 0;

  useEffect(() => {
    setCandOffset(0);
    setPagedCandidates(null);
    setPagedCandTotal(null);
  }, [activeWaveId]);

  useEffect(() => {
    if (!activeWaveId || (candOffset === 0 && activeWaveTotal <= activeWavePreviewLen)) {
      setPagedCandidates(null);
      setPagedCandTotal(null);
      return;
    }
    const ctrl = new AbortController();
    setCandLoading(true);
    cockpitApi
      .fetchWaveCandidates(activeWaveId, { offset: candOffset, limit: CANDIDATES_PAGE_SIZE, signal: ctrl.signal })
      .then((page) => {
        if (!ctrl.signal.aborted) {
          setPagedCandidates(page.candidates);
          setPagedCandTotal(page.total);
          setCandLoading(false);
        }
      })
      .catch(() => {
        if (!ctrl.signal.aborted) {
          setPagedCandidates(null);
          setPagedCandTotal(null);
          setCandLoading(false);
        }
      });
    return () => ctrl.abort();
  }, [activeWaveId, activeWavePreviewLen, activeWaveTotal, candOffset]);

  const progPoints = progression.map((step) => ({
    waveId: step.wave_id,
    label: step.label,
    shape: step.dimension_shape,
    speedupX: step.stock_comparison ? step.best_speedup_x : null,
    stock: step.stock_comparison,
    decodeTokS: step.best_decode_tok_s,
    quant: step.best_quant,
  }));
  const previewCandidates = activeWave ? candidatesByWave.get(activeWave.wave_id) ?? [] : [];
  const totalCandidatesCount = Math.max(pagedCandTotal ?? 0, activeWaveTotal, previewCandidates.length);
  const activeCandidates = pagedCandidates ?? previewCandidates;
  const maxSpeedupX = Math.max(1.75, ...progPoints.map((point) => point.speedupX ?? 0),
    ...activeCandidates.map((row) => row.stock_comparison ? row.ci95?.[1] ?? row.speedup_x ?? 0 : 0));
  const hasComparison = progPoints.some((point) => point.speedupX !== null);

  if (waves.length === 0) {
    return (
      <div className="ck-card" style={{ borderLeft: '4px solid #2563eb' }} data-testid="cdr-wave-carryover-panel">
        <div className="ck-card-title">
          <span>C × D × R Combinatorial Waves &amp; X-Factor Speedup Carryover</span>
        </div>
        <p data-testid="factory-runs-carryover-empty">No wave receipts for {activeProfile.shortName} · {activeProfile.model}.</p>
      </div>
    );
  }

  // Progression SVG coordinates
  const svgW = 1180;
  const svgH = 215;
  const pLeft = 72;
  const pRight = 1130;
  const pTop = 28;
  const pBottom = 166;
  const yMin = Math.min(0.9, ...progPoints.flatMap((point) => point.speedupX === null ? [] : [point.speedupX]));
  const yMax = maxSpeedupX;
  const xAt = (idx: number, total: number) =>
    total <= 1 ? (pLeft + pRight) / 2 : Number((pLeft + (idx / (total - 1)) * (pRight - pLeft)).toFixed(1));
  const yAt = (val: number) => {
    const clamped = Math.max(yMin, Math.min(yMax, val));
    return Number((pBottom - ((clamped - yMin) / (yMax - yMin)) * (pBottom - pTop)).toFixed(1));
  };

  const latestPeak = progPoints.at(-1);

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cdr-wave-carryover-panel">
      {/* 1. Wave-Over-Wave X-Factor Carryover Progression Chart */}
      <div className="ck-card" style={{ borderLeft: '4px solid #2563eb', padding: '14px 16px' }}>
        <div className="ck-card-title" style={{ marginBottom: 8, flexWrap: 'wrap' }}>
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span>C × D × R Wave-over-Wave Peak Carryover (X-Factor Speedup vs GPU Stock)</span>
            <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 9.8 }}>
              {activeProfile.shortName} · {activeProfile.modelLabel.split(' ')[0]}
            </span>
            {latestPeak?.speedupX != null && (
              <span className="ck-pill ck-pill-l2 ck-mono" style={{ fontSize: 9.8 }}>
                Peak: {latestPeak.speedupX.toFixed(3)}× ({latestPeak.decodeTokS.toFixed(1)} tok/s · {latestPeak.quant})
              </span>
            )}
          </div>
          <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
            {waves.map((w) => (
              <button
                key={w.wave_id}
                type="button"
                className={`ck-sub-btn ${activeWave?.wave_id === w.wave_id ? 'on-l1' : ''}`}
                style={{ fontSize: 10.5, padding: '3px 9px' }}
                title={`Wave ID: ${w.wave_id}`}
                onClick={() => setSelectedWaveId(w.wave_id)}
                data-testid="factory-runs-carryover-select-wave"
                data-variant={w.wave_id}
              >
                {formatHumanWaveLabel(w)}
              </button>
            ))}
            {onJumpToIntake && activeWave?.best_candidate_id && (
              <button
                type="button"
                className="ck-btn ck-btn-l1"
                style={{ padding: '4px 10px', fontSize: 10.8 }}
                onClick={() => onJumpToIntake(activeWave.best_candidate_id!)}
                data-testid="factory-runs-carryover-winner"
              >
                Carry Winner to Next Wave →
              </button>
            )}
          </div>
        </div>

        {!hasComparison && (
          <p data-testid="factory-runs-carryover-comparison-unavailable">Stock comparison unavailable for these wave receipts.</p>
        )}
        {hasComparison && <svg viewBox={`0 0 ${svgW} ${svgH}`} width="100%" style={{ maxHeight: 235 }} xmlns="http://www.w3.org/2000/svg" data-testid="wave-carryover-svg">
          {/* Horizontal Grid Lines (1.0x, 1.25x, 1.5x, 1.75x...) */}
          {[1.0, 1.25, 1.5, 1.75, 2.0].filter((v) => v <= yMax + 0.01).map((tick) => {
            const y = yAt(tick);
            const isBase = tick === 1.0;
            return (
              <g key={`x-y-${tick}`}>
                <line
                  x1={pLeft}
                  y1={y}
                  x2={pRight}
                  y2={y}
                  stroke={isBase ? '#94a3b8' : '#e2e8f0'}
                  strokeWidth={isBase ? 1.5 : 1}
                  strokeDasharray={isBase ? '6,4' : '3,4'}
                />
                <text
                  x={pLeft - 10}
                  y={y + 4}
                  textAnchor="end"
                  fill={isBase ? '#334155' : '#64748b'}
                  fontSize="10"
                  fontWeight={isBase ? 800 : 650}
                  fontFamily="SF Mono,Menlo,monospace"
                >
                  {tick.toFixed(2)}×
                </text>
              </g>
            );
          })}

          {progPoints.map((point, i) => {
            const previous = progPoints[i - 1];
            return previous?.speedupX != null && point.speedupX != null && (
              <line key={point.waveId}
                x1={xAt(i - 1, progPoints.length)} y1={yAt(previous.speedupX)}
                x2={xAt(i, progPoints.length)} y2={yAt(point.speedupX)}
                stroke="#2563eb" strokeWidth="3.2" />
            );
          })}

          {/* Nodes — smart de-cluttered labels when > 6 waves so labels never collide */}
          {(() => {
            const dense = progPoints.length > 6;
            const labeledX: number[] = [];
            const shouldShowValueLabel = progPoints.map((pt, i) => {
              if (!dense) return true;
              const isFirst = i === 0;
              const isLast = i === progPoints.length - 1;
              const isSelected = Boolean(pt.waveId && pt.waveId === activeWave?.wave_id);
              const prev = i > 0 ? progPoints[i - 1] : null;
              const bigJump = prev?.speedupX != null && pt.speedupX != null && Math.abs(pt.speedupX - prev.speedupX) >= 0.08;
              return isFirst || isLast || isSelected || bigJump;
            });

            // Enforce minimum 96px horizontal clearance between value labels (keep first & last priority)
            const finalShowValue = new Array<boolean>(progPoints.length).fill(false);
            const priorityOrder = [
              progPoints.length - 1,
              0,
              ...progPoints
                .map((_, i) => i)
                .filter((i) => i !== 0 && i !== progPoints.length - 1 && shouldShowValueLabel[i]),
            ];
            for (const i of priorityOrder) {
              if (i < 0 || i >= progPoints.length || progPoints[i].speedupX === null) continue;
              const cx = xAt(i, progPoints.length);
              if (labeledX.every((lx) => Math.abs(lx - cx) >= 96)) {
                finalShowValue[i] = true;
                labeledX.push(cx);
              }
            }

            const shortTick = (pt: (typeof progPoints)[number], i: number) => {
              if (!dense) return pt.label.length > 22 ? `${pt.label.slice(0, 20)}…` : pt.label;
              return `W${i + 1}`;
            };

            return progPoints.map((pt, i) => {
              const cx = xAt(i, progPoints.length);
              const cy = pt.speedupX === null ? null : yAt(pt.speedupX);
              const isSelected = Boolean(pt.waveId && pt.waveId === activeWave?.wave_id);
              const isPeak = pt === latestPeak;
              const col = isPeak ? '#059669' : '#2563eb';
              const anchor = i === 0 ? 'start' : i === progPoints.length - 1 ? 'end' : 'middle';
              const labelX = i === 0 ? Math.max(pLeft, cx - 4) : i === progPoints.length - 1 ? Math.min(pRight, cx + 4) : cx;
              return (
                <g
                  key={pt.waveId}
                  style={{ cursor: 'pointer' }}
                  onClick={() => setSelectedWaveId(pt.waveId)}
                >
                  <title>{`${pt.label} (${pt.quant}) · ${pt.decodeTokS.toFixed(1)} tok/s · ${pt.stock && pt.speedupX !== null
                    ? `${pt.speedupX.toFixed(3)}× vs ${pt.stock.decode_tok_s.toFixed(2)} tok/s stock (row ${pt.stock.row + 1})`
                    : 'Stock comparison unavailable'}`}</title>
                  {cy !== null && isSelected && <circle cx={cx} cy={cy} r="12" fill="rgba(37,99,235,0.18)" />}
                  {cy !== null && <circle cx={cx} cy={cy} r={isPeak || isSelected ? 6.5 : 5} fill={col} stroke="#ffffff" strokeWidth="2" />}
                  {cy !== null && pt.speedupX !== null && finalShowValue[i] && (
                    <text
                      x={labelX}
                      y={cy - 12}
                      textAnchor={anchor}
                      fill={col}
                      fontSize="10.2"
                      fontWeight="800"
                      fontFamily="SF Mono,Menlo,monospace"
                    >
                      {pt.speedupX.toFixed(2)}× ({pt.decodeTokS.toFixed(0)})
                    </text>
                  )}
                  <text
                    x={cx}
                    y={pBottom + 17}
                    textAnchor="middle"
                    fill={isSelected ? '#1d4ed8' : '#0f172a'}
                    fontSize={dense ? '9.5' : '10'}
                    fontWeight={isSelected ? 800 : 700}
                  >
                    {shortTick(pt, i)}
                  </text>
                  {(!dense || i === 0 || i === progPoints.length - 1 || isSelected) && (
                    <text x={cx} y={pBottom + 31} textAnchor={anchor} fill="#64748b" fontSize="8.8" fontFamily="SF Mono,Menlo,monospace">
                      {pt.quant}
                    </text>
                  )}
                </g>
              );
            });
          })()}
        </svg>}
      </div>

      {/* 2. Selected Wave Candidate X-Factor Speedup + 95% CI + Stage 1/Parity + Pruned Decisions */}
      {activeWave && (
        <div className="ck-card" data-testid="wave-candidates-leaderboard">
          <div className="ck-card-title" style={{ flexWrap: 'wrap' }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span>
                Wave Detail: <strong>{activeWave.display_title || activeWave.label}</strong>
              </span>
              <span
                className={`ck-pill ${!activeWave.historical && activeWave.status === 'running' ? 'ck-pill-l2' : 'ck-pill-muted'} ck-mono`}
                style={{ fontSize: 9.8, fontWeight: 700 }}
                data-testid="wave-freshness-badge"
              >
                {!activeWave.historical && activeWave.status === 'running' ? '● LIVE RUN' : 'HISTORICAL'}
              </span>
              {activeWave.status === 'failed' && (
                <span className="ck-pill ck-pill-danger" data-testid="factory-runs-wave-status" data-variant="failed">
                  Failed · retained evidence
                </span>
              )}
              <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 9.6 }}>
                Shape: {activeWave.dimension_shape}
              </span>
              <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 9.6 }}>
                Target: {activeWave.target_profile} · {activeWave.model}
              </span>
              {activeWave.parent_winner && (
                <span className="ck-pill ck-pill-l2 ck-mono" style={{ fontSize: 9.6 }}>
                  Parent Carryover: {activeWave.parent_winner}
                </span>
              )}
              {activeWave.tlc_passed !== null && (
                <span className={`ck-pill ${activeWave.tlc_passed ? 'ck-pill-l2' : 'ck-pill-danger'}`} style={{ fontSize: 9.5 }}>
                  TLC: {activeWave.tlc_passed ? 'PASS ✓' : 'FAIL ✗'}
                </span>
              )}
            </div>
            <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
              <span className="ck-pill ck-pill-muted ck-mono">
                {activeWave.evaluated_count}/{activeWave.total_candidates} evaluated · {activeWave.pruned_count} pruned
              </span>
              {activeWave.pruned_decisions.length > 0 && (
                <button
                  type="button"
                  className="ck-btn ck-btn-ghost"
                  style={{ padding: '3px 9px', fontSize: 10.5 }}
                  onClick={() => setShowPruned((v) => !v)}
                >
                  {showPruned ? 'Hide Pruned Reasons' : `Show Pruned (${activeWave.pruned_decisions.length})`}
                </button>
              )}
            </div>
          </div>

          {activeWave.status && !!activeWave.ir_artifacts?.length && (
            <div style={{ display: 'flex', gap: 8, flexWrap: 'wrap' }} data-testid="factory-runs-wave-artifacts">
              {activeWave.ir_artifacts.map((artifact) => (
                <a
                  key={artifact.name}
                  href={cockpitApi.waveArtifactUrl(activeWave.wave_id, artifact.name)}
                  target="_blank"
                  rel="noreferrer"
                  className="ck-pill ck-pill-muted"
                  data-testid="factory-runs-wave-artifact-link"
                  data-variant={artifact.name}
                >
                  {artifact.label}
                </a>
              ))}
            </div>
          )}

          {totalCandidatesCount > CANDIDATES_PAGE_SIZE && (
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                flexWrap: 'wrap',
                gap: 8,
                padding: '6px 10px',
                marginBottom: 8,
                borderRadius: 7,
                border: '1px solid #e2e8f0',
                background: '#f8fafc',
                fontSize: 10.8,
              }}
              data-testid="wave-candidates-pagination"
            >
              <span className="ck-mono" style={{ color: '#334155' }}>
                Showing <strong>{candOffset + 1}–{Math.min(totalCandidatesCount, candOffset + activeCandidates.length)}</strong> of{' '}
                <strong>{totalCandidatesCount}</strong> candidates{candLoading ? ' · Loading…' : ''}
              </span>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
                <button
                  type="button"
                  className="ck-btn ck-btn-ghost"
                  style={{ padding: '2px 8px', fontSize: 10.6 }}
                  disabled={candOffset === 0 || candLoading}
                  onClick={() => setCandOffset((prev) => Math.max(0, prev - CANDIDATES_PAGE_SIZE))}
                  data-testid="wave-candidates-prev-page"
                >
                  ← Prev
                </button>
                <span className="ck-mono" style={{ color: '#475569' }}>
                  Page {Math.floor(candOffset / CANDIDATES_PAGE_SIZE) + 1} / {Math.max(1, Math.ceil(totalCandidatesCount / CANDIDATES_PAGE_SIZE))}
                </span>
                <button
                  type="button"
                  className="ck-btn ck-btn-ghost"
                  style={{ padding: '2px 8px', fontSize: 10.6 }}
                  disabled={candOffset + CANDIDATES_PAGE_SIZE >= totalCandidatesCount || candLoading}
                  onClick={() => setCandOffset((prev) => prev + CANDIDATES_PAGE_SIZE)}
                  data-testid="wave-candidates-next-page"
                >
                  Next →
                </button>
              </div>
            </div>
          )}

          <div style={{ overflowX: 'auto' }}>
            <table className="ck-table">
              <thead>
                <tr>
                  <th>Candidate</th>
                  <th>C / D / R Stack</th>
                  <th>Fresh Decode</th>
                  <th>X-Factor Speedup &amp; 95% CI</th>
                  <th>TTFT</th>
                  <th>Peak VRAM ({activeProfile.memoryCapValue.toLocaleString()} {activeProfile.memoryCapUnit})</th>
                  <th>Stage 1 &amp; Parity</th>
                </tr>
              </thead>
              <tbody>
                {activeCandidates.map((c) => {
                  const ttft = clientTtftValue(c.ttft_ms, c.ttft_provenance);
                  const xVal = c.speedup_x ?? 1.0;
                  const barPct = Math.min(100, Math.max(4, (xVal / maxSpeedupX) * 100));
                  const basePct = Math.min(100, (1.0 / maxSpeedupX) * 100);
                  const ciLeft = c.ci95 ? Math.min(100, Math.max(0, (c.ci95[0] / maxSpeedupX) * 100)) : null;
                  const ciRight = c.ci95 ? Math.min(100, Math.max(0, (c.ci95[1] / maxSpeedupX) * 100)) : null;
                  const vramOver =
                    activeProfile.memoryKind === 'discrete_vram' &&
                    c.vram_peak_mib !== null &&
                    c.vram_peak_mib > activeProfile.memoryCapValue;
                  return (
                    <tr
                      key={JSON.stringify([c.source, c.id, c.gpu])}
                      className={c.is_pareto ? 'winner-row' : !c.eligible ? 'blocked-row' : ''}
                    >
                      <td>
                        <strong className="ck-mono" style={{ fontSize: 11 }}>{c.id}</strong>{' '}
                        {c.control && (
                          <span className="ck-pill ck-pill-muted" style={{ fontSize: 9, padding: '1px 5px' }}>
                            Control
                          </span>
                        )}
                        {c.is_pareto && (
                          <span className="ck-pill ck-pill-amber" style={{ fontSize: 9, padding: '1px 5px', marginLeft: 3 }}>
                            ★ Pareto
                          </span>
                        )}
                      </td>
                      <td className="ck-mono" style={{ fontSize: 10.2, color: '#475569' }}>
                        <span style={{ color: '#1d4ed8' }}>C:</span> {c.stack.C} ·{' '}
                        <span style={{ color: '#059669' }}>D:</span> {c.stack.D} ·{' '}
                        <span style={{ color: '#7c3aed' }}>R:</span> {c.stack.R}
                      </td>
                      <td className="ck-mono" style={{ fontWeight: 800, color: c.eligible ? '#991b1b' : '#94a3b8' }}>
                        {candidateDecodeLabel(c)}
                      </td>
                      <td style={{ minWidth: 210 }}>
                        {c.stock_comparison && c.speedup_x !== null ? (
                          <div style={{ display: 'flex', flexDirection: 'column', gap: 3 }}>
                            <div style={{ position: 'relative', height: 10, background: '#f1f5f9', borderRadius: 5 }}>
                              <div
                                style={{
                                  position: 'absolute',
                                  left: `${basePct}%`,
                                  top: -2,
                                  bottom: -2,
                                  width: 1.5,
                                  background: '#64748b',
                                }}
                                title={`1.000× matched stock · ${c.stock_comparison.decode_tok_s.toFixed(2)} tok/s`}
                              />
                              <div
                                style={{
                                  width: `${barPct}%`,
                                  height: '100%',
                                  borderRadius: 5,
                                  background: !c.eligible ? '#dc2626' : xVal >= 1.05 ? '#059669' : '#2563eb',
                                }}
                              />
                              {ciLeft !== null && ciRight !== null && (
                                <div
                                  style={{
                                    position: 'absolute',
                                    left: `${ciLeft}%`,
                                    width: `${Math.max(1.5, ciRight - ciLeft)}%`,
                                    top: 3.5,
                                    height: 3,
                                    background: '#0f172a',
                                    borderRadius: 2,
                                  }}
                                  title={`95% CI [${c.ci95![0].toFixed(3)}, ${c.ci95![1].toFixed(3)}]×`}
                                />
                              )}
                            </div>
                            <span className="ck-mono" style={{ fontSize: 10, color: '#334155' }}>
                              <strong>{c.speedup_x.toFixed(3)}×</strong>
                              {c.ci95 ? ` [${c.ci95[0].toFixed(3)}, ${c.ci95[1].toFixed(3)}]×` : ''}{' '}
                              {c.comparison_baseline ? `vs ${c.comparison_baseline}` : ''}
                            </span>
                          </div>
                        ) : (
                          <span className="ck-mono" style={{ color: '#94a3b8' }}>—</span>
                        )}
                      </td>
                      <td className="ck-mono" style={{ color: '#1e40af' }}>
                        {ttft !== null ? `${ttft.toFixed(2)} ms` : 'Unavailable'}
                      </td>
                      <td className="ck-mono" style={{ color: vramOver ? '#dc2626' : '#0f172a', fontWeight: vramOver ? 800 : 500 }}>
                        {c.vram_peak_mib !== null ? `${c.vram_peak_mib.toLocaleString()} MiB` : '—'}
                      </td>
                      <td>
                        <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap' }}>
                          {c.screen_status && screenLabels[c.screen_status] && (
                            <span
                              className={`ck-pill ${c.screen_ok === false || c.screen_status === 'screen_error' ? 'ck-pill-danger' : 'ck-pill-muted'}`}
                              style={{ fontSize: 9.2 }}
                            >
                              {screenLabels[c.screen_status]}
                            </span>
                          )}
                          <span
                            className={`ck-pill ${
                              c.stage1 === true ? 'ck-pill-l2' : c.stage1 === false ? 'ck-pill-danger' : 'ck-pill-muted'
                            }`}
                            style={{ fontSize: 9.2 }}
                          >
                            S1: {c.stage1 === true ? 'PASS' : c.stage1 === false ? 'FAIL' : 'N/A'}
                          </span>
                          <span
                            className={`ck-pill ${
                              c.parity === true ? 'ck-pill-l2' : c.parity === false ? 'ck-pill-danger' : 'ck-pill-muted'
                            }`}
                            style={{ fontSize: 9.2 }}
                          >
                            Parity: {c.parity === true ? 'PASS' : c.parity === false ? 'FAIL' : 'N/A'}
                          </span>
                        </div>
                      </td>
                    </tr>
                  );
                })}
              </tbody>
            </table>
          </div>

          {/* Pruned Candidates & Negative-Lesson Drop Reasons */}
          {showPruned && activeWave.pruned_decisions.length > 0 && (
            <div
              style={{
                marginTop: 12,
                padding: '10px 12px',
                borderRadius: 8,
                background: '#fffbeb',
                border: '1px solid #fde68a',
              }}
              data-testid="wave-pruned-decisions"
            >
              <div style={{ fontSize: 11.2, fontWeight: 800, color: '#92400e', marginBottom: 6 }}>
                Pruned Combinations &amp; Tactics Ledger Decisions ({activeWave.pruned_decisions.length})
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
                {activeWave.pruned_decisions.slice(0, 12).map((d, i) => (
                  <div key={`${d.candidate_id}-${i}`} style={{ fontSize: 10.6, color: '#451a03' }}>
                    <span className="ck-pill ck-pill-amber" style={{ fontSize: 9, padding: '0 5px', marginRight: 6 }}>
                      {d.kind}
                    </span>
                    <strong className="ck-mono">{d.candidate_id}</strong>: {d.reason}
                  </div>
                ))}
              </div>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
