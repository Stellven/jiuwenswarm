import { useMemo, useState } from 'react';
import {
  cockpitApi,
  type CdrWaveSummary,
  type WaveCdrReportPayload,
} from './cockpitApi';
import {
  buildCdrHeatmapModel,
  normalizeHeatIntensity,
  type CdrHeatmapCell,
  type CdrHeatmapViewMode,
} from './cdrHeatmapModel';

interface CdrHeatmapRevealProps {
  report: WaveCdrReportPayload;
  activeWave?: CdrWaveSummary | null;
  roundIndex?: number;
}

function heatColors(
  cell: CdrHeatmapCell,
  mode: CdrHeatmapViewMode,
  minPred: number | null,
  maxPred: number | null,
  minAct: number | null,
  maxAct: number | null,
): { bg: string; border: string; text: string } {
  if (cell.status === 'pruned') {
    return { bg: '#f8fafc', border: '1px dashed #cbd5e1', text: '#94a3b8' };
  }
  if (cell.parity === false) {
    return { bg: '#fef2f2', border: '1px solid #fecaca', text: '#991b1b' };
  }
  const value =
    mode === 'predicted'
      ? cell.predicted_tok_s
      : mode === 'actual'
        ? cell.actual_tok_s
        : (cell.actual_tok_s ?? cell.predicted_tok_s);
  const useActualScale = mode === 'actual' || (mode === 'split' && cell.actual_tok_s != null);
  const intensity = normalizeHeatIntensity(
    value,
    useActualScale ? minAct : minPred,
    useActualScale ? maxAct : maxPred,
  );

  if (cell.isWinner) {
    return {
      bg: 'linear-gradient(135deg, #ecfdf5 0%, #fef3c7 100%)',
      border: '2px solid #d97706',
      text: '#064e3b',
    };
  }
  if (value == null) {
    return { bg: '#f8fafc', border: '1px solid #e2e8f0', text: '#64748b' };
  }
  if (mode === 'predicted') {
    // Violet-indigo heat ramp for CDR-2 predicted surface
    const alpha = (0.1 + intensity * 0.28).toFixed(2);
    return {
      bg: `rgba(124, 58, 237, ${alpha})`,
      border: '1px solid rgba(124, 58, 237, 0.35)',
      text: '#3b0764',
    };
  }
  // Emerald-teal heat ramp for Lab actuals / split reveal
  const alpha = (0.1 + intensity * 0.3).toFixed(2);
  return {
    bg: `rgba(16, 185, 129, ${alpha})`,
    border: '1px solid rgba(5, 150, 105, 0.35)',
    text: '#064e3b',
  };
}

export function CdrHeatmapReveal({
  report,
  activeWave,
  roundIndex = 1,
}: CdrHeatmapRevealProps) {
  const [viewMode, setViewMode] = useState<CdrHeatmapViewMode>('split');
  const [focusedComboId, setFocusedComboId] = useState<string | null>(null);

  const model = useMemo(
    () => buildCdrHeatmapModel(report, activeWave, roundIndex),
    [report, activeWave, roundIndex],
  );

  const focusedCell = useMemo(() => {
    if (focusedComboId) {
      const found = model.allCells.find((c) => c.combo_id === focusedComboId);
      if (found) return found;
    }
    return model.winnerCell ?? model.allCells[0] ?? null;
  }, [focusedComboId, model]);

  if (model.computeRows.length === 0 || model.drColumns.length === 0) {
    return null;
  }

  const { promotion } = model;
  const isNative = report.source === 'cdr_report';

  return (
    <div
      style={{
        display: 'flex',
        flexDirection: 'column',
        gap: 10,
        padding: '12px 14px',
        borderRadius: 10,
        border: '1px solid #e2e8f0',
        background: '#ffffff',
      }}
      data-testid="cdr-heatmap-section"
    >
      {/* Header + Mode Switcher */}
      <div
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 8,
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <strong style={{ fontSize: 12.5, color: '#0f172a' }}>
            Predicted vs. Actual C × (D × R) Heatmap Reveal
          </strong>
          <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 10 }}>
            {model.computeRows.length} C rows × {model.drColumns.length} (D×R) cols
          </span>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <div
            role="group"
            aria-label="Heatmap reveal mode"
            data-testid="cdr-heatmap-mode-toggle"
            style={{
              display: 'inline-flex',
              borderRadius: 7,
              border: '1px solid #cbd5e1',
              overflow: 'hidden',
              background: '#f8fafc',
            }}
          >
            {(
              [
                ['split', 'Pred vs Actual'],
                ['predicted', 'Predicted (CDR-2)'],
                ['actual', 'Actual (Lab)'],
              ] as const
            ).map(([key, label]) => {
              const active = viewMode === key;
              return (
                <button
                  key={key}
                  type="button"
                  data-testid={`cdr-heatmap-mode-${key}`}
                  onClick={() => setViewMode(key)}
                  style={{
                    border: 'none',
                    padding: '4px 9px',
                    fontSize: 10.5,
                    fontWeight: active ? 700 : 500,
                    cursor: 'pointer',
                    background: active ? '#5b21b6' : 'transparent',
                    color: active ? '#ffffff' : '#475569',
                  }}
                >
                  {label}
                </button>
              );
            })}
          </div>

          {isNative && (
            <a
              href={cockpitApi.waveArtifactUrl(report.wave_id, 'predicted-heatmap.json')}
              target="_blank"
              rel="noreferrer"
              className="ck-src-btn ck-src-btn-l2"
            >
              predicted-heatmap.json
            </a>
          )}
        </div>
      </div>

      {/* Round N+1 Baseline Promotion Indicator */}
      <div
        data-testid="cdr-round-promotion-badge"
        style={{
          display: 'flex',
          justifyContent: 'space-between',
          alignItems: 'center',
          flexWrap: 'wrap',
          gap: 8,
          padding: '8px 11px',
          borderRadius: 8,
          border: promotion.promoted ? '1px solid #f59e0b' : '1px solid #e2e8f0',
          background: promotion.promoted
            ? 'linear-gradient(90deg, #fffbeb 0%, #ecfdf5 100%)'
            : '#f8fafc',
          fontSize: 11.5,
        }}
      >
        {promotion.promoted ? (
          <>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span
                className="ck-pill ck-mono"
                style={{
                  background: '#fef3c7',
                  color: '#92400e',
                  border: '1px solid #f59e0b',
                  fontWeight: 800,
                  fontSize: 10,
                }}
              >
                ★ #1 VERIFIED WINNER
              </span>
              <span className="ck-mono" style={{ fontWeight: 700, color: '#0f172a' }}>
                {promotion.winnerComboId}
              </span>
              {promotion.winnerLabel && (
                <span className="ck-mono" style={{ fontSize: 10.5, color: '#475569' }}>
                  ({promotion.winnerLabel})
                </span>
              )}
              <span className="ck-mono" style={{ fontWeight: 800, color: '#047857' }}>
                {promotion.winnerActualTokS?.toFixed(2)} tok/s
                {promotion.speedupX != null ? ` · ${promotion.speedupX.toFixed(2)}×` : ''}
              </span>
            </div>
            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
              <span
                className="ck-pill ck-pill-l2 ck-mono"
                style={{ fontSize: 10, fontWeight: 700 }}
              >
                → Promoted to Round {promotion.nextRound} Baseline
              </span>
              {promotion.top3Hit === true && (
                <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 9.8 }}>
                  Predicted Top-3 Hit
                </span>
              )}
            </div>
          </>
        ) : (
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap', color: '#475569' }}>
            <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 10 }}>
              Round {promotion.nextRound} Baseline Promotion
            </span>
            <span>Awaiting parity-verified Lab winner from Round {promotion.currentRound}.</span>
          </div>
        )}
      </div>

      {/* 2D Heatmap Grid: Rows = Compute (C), Columns = Data x Runtime (D x R) */}
      <div style={{ overflowX: 'auto', maxWidth: '100%' }}>
        <table
          data-testid="cdr-heatmap-grid"
          style={{
            width: '100%',
            borderCollapse: 'separate',
            borderSpacing: 6,
            fontSize: 11,
          }}
        >
          <thead>
            <tr>
              <th
                style={{
                  textAlign: 'left',
                  padding: '6px 8px',
                  fontSize: 10,
                  color: '#64748b',
                  textTransform: 'uppercase',
                  fontWeight: 700,
                  minWidth: 120,
                  background: '#f8fafc',
                  borderRadius: 6,
                  border: '1px solid #e2e8f0',
                }}
              >
                Compute (C) ↓ \ Data × Runtime (D × R) →
              </th>
              {model.drColumns.map((col) => (
                <th
                  key={col.key}
                  style={{
                    textAlign: 'center',
                    padding: '6px 8px',
                    minWidth: 112,
                    background: '#f8fafc',
                    borderRadius: 6,
                    border: '1px solid #e2e8f0',
                    verticalAlign: 'middle',
                  }}
                >
                  <div className="ck-mono" style={{ fontSize: 10.5, fontWeight: 700, color: '#0f172a' }}>
                    D: {col.data}
                  </div>
                  <div className="ck-mono" style={{ fontSize: 9.8, color: '#64748b', fontWeight: 600 }}>
                    R: {col.runtime}
                  </div>
                </th>
              ))}
            </tr>
          </thead>
          <tbody>
            {model.computeRows.map((cRow) => (
              <tr key={cRow}>
                <th
                  scope="row"
                  className="ck-mono"
                  style={{
                    textAlign: 'left',
                    padding: '8px 10px',
                    background: '#f8fafc',
                    borderRadius: 6,
                    border: '1px solid #e2e8f0',
                    color: '#0f172a',
                    fontWeight: 700,
                    fontSize: 10.8,
                    whiteSpace: 'nowrap',
                  }}
                >
                  C: {cRow}
                </th>
                {model.drColumns.map((col) => {
                  const cell = model.cellsByKey[`${cRow}::${col.key}`];
                  if (!cell) {
                    return (
                      <td
                        key={col.key}
                        style={{
                          textAlign: 'center',
                          padding: '8px 6px',
                          borderRadius: 7,
                          background: '#f8fafc',
                          border: '1px dashed #e2e8f0',
                          color: '#94a3b8',
                          fontSize: 10,
                        }}
                      >
                        —
                      </td>
                    );
                  }
                  const palette = heatColors(
                    cell,
                    viewMode,
                    model.minPredicted,
                    model.maxPredicted,
                    model.minActual,
                    model.maxActual,
                  );
                  const isFocused = focusedCell?.combo_id === cell.combo_id;
                  return (
                    <td
                      key={col.key}
                      data-testid={cell.isWinner ? 'cdr-heatmap-winner-cell' : 'cdr-heatmap-cell'}
                      data-combo-id={cell.combo_id}
                      data-winner={cell.isWinner ? 'true' : 'false'}
                      onClick={() => setFocusedComboId(cell.combo_id)}
                      title={`${cell.combo_id}: C=${cell.compute}, D=${cell.data}, R=${cell.runtime}`}
                      style={{
                        padding: '7px 8px',
                        borderRadius: 8,
                        background: palette.bg,
                        border: palette.border,
                        color: palette.text,
                        cursor: 'pointer',
                        textAlign: 'center',
                        boxShadow: isFocused ? '0 0 0 2px rgba(91, 33, 182, 0.35)' : undefined,
                        verticalAlign: 'middle',
                      }}
                    >
                      {cell.isWinner && (
                        <div
                          className="ck-mono"
                          style={{
                            fontSize: 9.2,
                            fontWeight: 800,
                            color: '#92400e',
                            marginBottom: 2,
                          }}
                        >
                          ★ #1 WINNER
                        </div>
                      )}
                      {cell.status === 'pruned' ? (
                        <div className="ck-mono" style={{ fontSize: 10, fontWeight: 600 }}>
                          PRUNED
                        </div>
                      ) : viewMode === 'predicted' ? (
                        <>
                          <div className="ck-mono" style={{ fontSize: 13, fontWeight: 800 }}>
                            {cell.predicted_tok_s != null ? `${cell.predicted_tok_s.toFixed(1)}` : '—'}
                          </div>
                          <div className="ck-mono" style={{ fontSize: 9.5, opacity: 0.85 }}>
                            Pred tok/s {cell.predictedRank != null ? `· #${cell.predictedRank}` : ''}
                          </div>
                        </>
                      ) : viewMode === 'actual' ? (
                        <>
                          <div className="ck-mono" style={{ fontSize: 13, fontWeight: 800 }}>
                            {cell.actual_tok_s != null ? `${cell.actual_tok_s.toFixed(1)}` : 'Pending'}
                          </div>
                          <div className="ck-mono" style={{ fontSize: 9.5, opacity: 0.85 }}>
                            {cell.parity === true
                              ? 'PASS'
                              : cell.parity === false
                                ? 'PARITY FAIL'
                                : cell.status}
                          </div>
                        </>
                      ) : (
                        <>
                          <div className="ck-mono" style={{ fontSize: 12.5, fontWeight: 800 }}>
                            {cell.actual_tok_s != null
                              ? `${cell.actual_tok_s.toFixed(1)}`
                              : cell.predicted_tok_s != null
                                ? `${cell.predicted_tok_s.toFixed(1)}*`
                                : '—'}
                            <span style={{ fontSize: 9.5, fontWeight: 600 }}> tok/s</span>
                          </div>
                          <div className="ck-mono" style={{ fontSize: 9.6, opacity: 0.88 }}>
                            Pred:{' '}
                            {cell.predicted_tok_s != null ? cell.predicted_tok_s.toFixed(1) : '—'}
                            {cell.delta_tok_s != null && (
                              <span
                                style={{
                                  marginLeft: 4,
                                  fontWeight: 700,
                                  color: cell.delta_tok_s >= 0 ? '#047857' : '#b45309',
                                }}
                              >
                                ({cell.delta_tok_s >= 0 ? '+' : ''}
                                {cell.delta_tok_s.toFixed(1)})
                              </span>
                            )}
                          </div>
                        </>
                      )}
                    </td>
                  );
                })}
              </tr>
            ))}
          </tbody>
        </table>
      </div>

      {/* Focused Cell Detail Strip */}
      {focusedCell && (
        <div
          className="ck-mono"
          style={{
            display: 'flex',
            flexWrap: 'wrap',
            gap: 10,
            alignItems: 'center',
            fontSize: 10.5,
            color: '#334155',
            padding: '6px 10px',
            background: '#f8fafc',
            borderRadius: 7,
            border: '1px solid #e2e8f0',
          }}
        >
          <strong>Cell: {focusedCell.combo_id}</strong>
          <span>
            C={focusedCell.compute} · D={focusedCell.data} · R={focusedCell.runtime}
          </span>
          <span>
            Pred: {focusedCell.predicted_tok_s != null ? `${focusedCell.predicted_tok_s.toFixed(1)} tok/s` : 'N/A'}
          </span>
          <span>
            Actual: {focusedCell.actual_tok_s != null ? `${focusedCell.actual_tok_s.toFixed(2)} tok/s` : 'Pending'}
          </span>
          {focusedCell.delta_tok_s != null && (
            <span style={{ color: focusedCell.delta_tok_s >= 0 ? '#059669' : '#b45309' }}>
              Δ {focusedCell.delta_tok_s >= 0 ? '+' : ''}
              {focusedCell.delta_tok_s.toFixed(2)} tok/s
              {focusedCell.delta_pct != null ? ` (${focusedCell.delta_pct >= 0 ? '+' : ''}${focusedCell.delta_pct}%)` : ''}
            </span>
          )}
          {focusedCell.rejectionReason && (
            <span style={{ color: '#b45309' }}>{focusedCell.rejectionReason}</span>
          )}
        </div>
      )}
    </div>
  );
}
