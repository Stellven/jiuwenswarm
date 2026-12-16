import { useEffect, useMemo, useState } from 'react';
import {
  cockpitApi,
  type CdrWaveSummary,
  type WaveCdrReportPayload,
} from './cockpitApi';
import { matchesBenchmarkScope, type HardwareModelProfileSpec } from './cockpitModel';

interface CdrMatrixInspectorPanelProps {
  waves?: CdrWaveSummary[] | null;
  activeProfile: HardwareModelProfileSpec;
}

function fmtNum(val: number | null | undefined, digits = 2, suffix = ''): string {
  if (val == null || !Number.isFinite(val)) return 'N/A';
  return `${val.toFixed(digits)}${suffix}`;
}

export function CdrMatrixInspectorPanel({
  waves,
  activeProfile,
}: CdrMatrixInspectorPanelProps) {
  const scopedWaves = useMemo(() => {
    const all = waves ?? [];
    const matching = all.filter((w) => matchesBenchmarkScope(w, activeProfile));
    const others = all.filter((w) => !matchesBenchmarkScope(w, activeProfile));
    // Include all waves (other models on the same or different targets remain inspectable)
    return [...matching, ...others];
  }, [waves, activeProfile]);
  const [selectedWaveId, setSelectedWaveId] = useState<string>('');
  const [report, setReport] = useState<WaveCdrReportPayload | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [showRejections, setShowRejections] = useState<boolean>(false);

  const effectiveWaveId = useMemo(() => {
    if (scopedWaves.length === 0) return '';
    if (selectedWaveId && scopedWaves.some((w) => w.wave_id === selectedWaveId)) {
      return selectedWaveId;
    }
    return scopedWaves[scopedWaves.length - 1].wave_id;
  }, [scopedWaves, selectedWaveId]);

  useEffect(() => {
    if (!effectiveWaveId) {
      setReport(null);
      setError(null);
      return;
    }
    const ctrl = new AbortController();
    setLoading(true);
    setError(null);
    cockpitApi
      .getWaveCdrReport(effectiveWaveId, ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) {
          setReport(data);
          setLoading(false);
        }
      })
      .catch((err) => {
        if (!ctrl.signal.aborted) {
          setReport(null);
          setError(err instanceof Error ? err.message : 'Failed to load CDR filter report');
          setLoading(false);
        }
      });
    return () => ctrl.abort();
  }, [effectiveWaveId]);

  if (scopedWaves.length === 0) {
    return null;
  }

  const funnel = report?.funnel;
  const eff = report?.effectiveness;
  const isNative = report?.source === 'cdr_report';
  const ledgerAndMemRejected =
    funnel && (funnel.rejected_ledger != null || funnel.rejected_memory != null)
      ? (funnel.rejected_ledger ?? 0) + (funnel.rejected_memory ?? 0)
      : null;

  return (
    <div
      className="ck-card"
      style={{ borderLeft: '4px solid #7c3aed', padding: '14px 16px' }}
      data-testid="cdr-matrix-inspector-panel"
    >
      <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 8, marginBottom: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span>CDR Pre-Compile Filter Funnel &amp; Predicted-vs-Actual Reveal</span>
          {report && (
            <span
              className={`ck-pill ${isNative ? 'ck-pill-l2' : 'ck-pill-muted'} ck-mono`}
              style={{ fontSize: 10 }}
              data-testid="cdr-inspector-source-badge"
            >
              {isNative ? 'Live 3-Stage CDR Report' : 'Historical Wave (Pre-CDR Telemetry)'}
            </span>
          )}
          {report?.disjoint_globs_verified === true && (
            <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 10 }}>
              Disjoint Patch Globs Verified
            </span>
          )}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <label
            htmlFor="cdr-wave-select"
            style={{ fontSize: 11, color: '#475569', fontWeight: 600 }}
          >
            Wave:
          </label>
          <select
            id="cdr-wave-select"
            className="ck-mono"
            style={{
              fontSize: 11,
              padding: '3px 8px',
              borderRadius: 6,
              border: '1px solid #cbd5e1',
              background: '#ffffff',
            }}
            value={effectiveWaveId}
            onChange={(e) => setSelectedWaveId(e.target.value)}
            data-testid="cdr-inspector-wave-select"
          >
            {[...scopedWaves].reverse().map((w) => (
              <option key={w.wave_id} value={w.wave_id}>
                {w.label || w.wave_id} ({w.dimension_shape || `${w.candidates.length} cands`})
              </option>
            ))}
          </select>
          {isNative && (
            <a
              href={cockpitApi.waveArtifactUrl(effectiveWaveId, 'cdr-filter-report.json')}
              target="_blank"
              rel="noreferrer"
              className="ck-src-btn ck-src-btn-l2"
            >
              cdr-filter-report.json
            </a>
          )}
        </div>
      </div>

      {loading && (
        <p className="ck-muted" style={{ margin: '6px 0' }}>
          Loading CDR filter telemetry for {effectiveWaveId}…
        </p>
      )}
      {error && (
        <p style={{ margin: '6px 0', color: '#dc2626', fontSize: 12 }}>
          CDR inspector unavailable: {error}
        </p>
      )}

      {report && funnel && eff && (
        <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }}>
          <div
            style={{
              fontSize: 11,
              color: '#475569',
              background: '#f8fafc',
              border: '1px solid #e2e8f0',
              borderRadius: 7,
              padding: '6px 10px',
              lineHeight: 1.4,
            }}
            data-testid="cdr-inspector-explainer"
          >
            <strong>Combinatorial Scheduler Flow:</strong> Sealed CC <strong>#patches</strong> multiply across{' '}
            <code>C × D × R</code> slots into <strong>#combinations</strong>, then pass through{' '}
            <strong>1st Filter (Traits)</strong> → <strong>2nd Filter (Ledger &amp; VRAM)</strong> →{' '}
            <strong>3rd Filter (Roofline + RSI Top-K)</strong> to deliver the top{' '}
            <strong>{report.deliveries_budget}</strong> candidates to Lab for real GPU{' '}
            <strong>Predicted vs Actual</strong> verification.
          </div>

          {/* 1. #Patches -> #Combinations -> 1st / 2nd / 3rd Filter -> Compile-Once Dedup */}
          <div
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(auto-fit, minmax(140px, 1fr))',
              gap: 8,
            }}
            data-testid="cdr-filter-funnel"
          >
            <div style={{ background: '#eff6ff', border: '1px solid #bfdbfe', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-patches">
              <div style={{ fontSize: 10, color: '#1d4ed8', textTransform: 'uppercase', fontWeight: 700 }}>
                # Patches (CC)
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#1e3a8a' }}>
                {funnel.patch_count ?? '—'}
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: '#1d4ed8' }}>
                Across {report.slots.length} CDR slots
              </div>
            </div>

            <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-combinations">
              <div style={{ fontSize: 10, color: '#64748b', textTransform: 'uppercase', fontWeight: 700 }}>
                # Combinations
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#0f172a' }}>
                {funnel.raw_total}
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: '#64748b' }}>
                Shape: {report.dimension_shape || 'C × D × R'}
              </div>
            </div>

            <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-filter-1">
              <div style={{ fontSize: 10, color: '#64748b', textTransform: 'uppercase', fontWeight: 700 }}>
                1st Filter · Traits
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#0f172a' }}>
                {funnel.after_traits ?? '—'}
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: funnel.rejected_traits ? '#b45309' : '#64748b' }}>
                {funnel.rejected_traits != null ? `-${funnel.rejected_traits} incompatible` : 'Pre-CDR wave'}
              </div>
            </div>

            <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-filter-2">
              <div style={{ fontSize: 10, color: '#64748b', textTransform: 'uppercase', fontWeight: 700 }}>
                2nd Filter · Ledger/Mem
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#0f172a' }}>
                {funnel.after_ledger ?? '—'}
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: ledgerAndMemRejected ? '#b45309' : '#64748b' }}>
                {ledgerAndMemRejected != null ? `-${ledgerAndMemRejected} pruned` : 'Pre-CDR wave'}
              </div>
            </div>

            <div style={{ background: '#f5f3ff', border: '1px solid #ddd6fe', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-filter-3">
              <div style={{ fontSize: 10, color: '#6d28d9', textTransform: 'uppercase', fontWeight: 700 }}>
                3rd Filter · Delivery Size
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#5b21b6' }}>
                {funnel.selected_top_k} / {report.deliveries_budget}
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: '#6d28d9' }}>
                {funnel.rejected_scorer != null
                  ? `-${funnel.rejected_scorer} ranked out`
                  : `${eff.filtered_out_combos} filtered before Lab`}
              </div>
            </div>

            <div style={{ background: '#ecfdf5', border: '1px solid #a7f3d0', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-dedup">
              <div style={{ fontSize: 10, color: '#047857', textTransform: 'uppercase', fontWeight: 700 }}>
                Compile-Once Dedup
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#065f46' }}>
                {funnel.unique_source_builds} builds
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: '#047857' }}>
                {fmtNum(eff.compile_dedup_ratio, 2, '×')} combos per build
              </div>
            </div>
          </div>

          {/* 2. Filter Effectiveness KPIs (guides human deliveries_per_run choice) */}
          <div
            style={{
              display: 'flex',
              flexWrap: 'wrap',
              gap: 10,
              alignItems: 'center',
              padding: '8px 12px',
              background: '#f8fafc',
              borderRadius: 8,
              border: '1px solid #e2e8f0',
              fontSize: 11.5,
            }}
            data-testid="cdr-effectiveness-kpis"
          >
            <strong style={{ color: '#334155' }}>Filter Effectiveness:</strong>
            <span className="ck-mono">
              Spearman ρ = <strong>{fmtNum(eff.spearman_rho, 3)}</strong>
            </span>
            <span className="ck-mono">
              MAE = <strong>{fmtNum(eff.mae_tok_s, 1, ' tok/s')}</strong>
            </span>
            <span className="ck-mono">
              Top-3 Hit ={' '}
              <strong style={{ color: eff.top_3_hit === true ? '#059669' : '#475569' }}>
                {eff.top_3_hit === true ? 'YES' : eff.top_3_hit === false ? 'NO' : 'N/A'}
              </strong>
            </span>
            <span className="ck-mono">
              Measured = <strong>{eff.measured_count}</strong> / {eff.delivered_combos}
            </span>
            {eff.winner_actual_tok_s != null && (
              <span className="ck-mono" style={{ color: '#047857' }}>
                Winner: <strong>{eff.winner_combo_id}</strong> ({eff.winner_actual_tok_s.toFixed(2)} tok/s)
              </span>
            )}
            {funnel.rejection_samples.length > 0 && (
              <button
                type="button"
                className="ck-btn ck-btn-ghost"
                style={{ marginLeft: 'auto', padding: '2px 8px', fontSize: 11 }}
                onClick={() => setShowRejections((v) => !v)}
              >
                {showRejections ? 'Hide' : 'Show'} {funnel.rejection_samples.length} Rejection Samples
              </button>
            )}
          </div>

          {showRejections && funnel.rejection_samples.length > 0 && (
            <div style={{ overflowX: 'auto' }}>
              <table className="ck-table" style={{ fontSize: 11 }}>
                <thead>
                  <tr>
                    <th>Stage</th>
                    <th>Combo / Choices</th>
                    <th>Rejection Reason</th>
                  </tr>
                </thead>
                <tbody>
                  {funnel.rejection_samples.slice(0, 12).map((rej, idx) => (
                    <tr key={`${rej.combo_id ?? idx}`}>
                      <td className="ck-mono">{rej.stage || 'filter'}</td>
                      <td className="ck-mono">
                        {rej.choices
                          ? Object.entries(rej.choices)
                              .map(([k, v]) => `${k}=${v}`)
                              .join(' · ')
                          : rej.combo_id || '—'}
                      </td>
                      <td>{rej.reason || 'Pruned by pre-compile rule'}</td>
                    </tr>
                  ))}
                </tbody>
              </table>
            </div>
          )}

          {/* 3. CDR Slot Inventory */}
          {report.slots.length > 0 && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 10, fontSize: 11 }}>
              {report.slots.map((slot) => {
                const slotId = slot.slot_id || slot.name || slot.dimension;
                const optCount = slot.option_count ?? slot.options.length;
                return (
                  <div
                    key={slotId}
                    style={{
                      flex: '1 1 220px',
                      background: '#ffffff',
                      border: '1px solid #e2e8f0',
                      borderRadius: 8,
                      padding: '6px 10px',
                    }}
                  >
                    <div style={{ fontWeight: 700, color: '#334155', marginBottom: 4 }}>
                      {slot.dimension.toUpperCase()} · <span className="ck-mono">{slotId}</span> ({optCount})
                    </div>
                    <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                      {slot.options.slice(0, 10).map((opt) => {
                        const label = typeof opt === 'string' ? opt : opt.name;
                        return (
                          <span key={label} className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 10 }}>
                            {label}
                          </span>
                        );
                      })}
                      {slot.options.length > 10 && (
                        <span className="ck-muted" style={{ fontSize: 10 }}>
                          +{slot.options.length - 10} more
                        </span>
                      )}
                    </div>
                  </div>
                );
              })}
            </div>
          )}

          {/* 4. Predicted vs. Actual Matrix Table */}
          {report.matrix.length > 0 && (
            <div style={{ overflowX: 'auto' }}>
              <table className="ck-table" data-testid="cdr-predicted-vs-actual-table">
                <thead>
                  <tr>
                    <th>Combo</th>
                    <th>Compute (C) × Data (D) × Runtime (R)</th>
                    <th>Predicted (tok/s)</th>
                    <th>Actual (tok/s)</th>
                    <th>Δ Error</th>
                    <th>Parity</th>
                    <th>Status</th>
                  </tr>
                </thead>
                <tbody>
                  {report.matrix.slice(0, 24).map((row) => {
                    const isWinner = eff.winner_combo_id != null && row.combo_id === eff.winner_combo_id;
                    const delta =
                      row.predicted_tok_s != null && row.actual_tok_s != null
                        ? row.actual_tok_s - row.predicted_tok_s
                        : null;
                    return (
                      <tr key={row.combo_id} className={isWinner ? 'winner-row' : ''}>
                        <td className="ck-mono" style={{ fontWeight: isWinner ? 800 : 600 }}>
                          {row.combo_id}
                          {isWinner && ' ★'}
                        </td>
                        <td className="ck-mono" style={{ fontSize: 11 }}>
                          {Object.entries(row.choices || {})
                            .map(([k, v]) => `${k[0].toUpperCase()}:${v}`)
                            .join(' × ')}
                        </td>
                        <td className="ck-mono">{fmtNum(row.predicted_tok_s, 1)}</td>
                        <td className="ck-mono" style={{ fontWeight: 700 }}>
                          {fmtNum(row.actual_tok_s, 2)}
                        </td>
                        <td
                          className="ck-mono"
                          style={{
                            color: delta == null ? '#64748b' : delta >= 0 ? '#059669' : '#b45309',
                          }}
                        >
                          {delta == null ? '—' : `${delta >= 0 ? '+' : ''}${delta.toFixed(1)}`}
                        </td>
                        <td>
                          {row.parity === true ? (
                            <span className="ck-pill ck-pill-l2" style={{ fontSize: 9.5 }}>
                              PASS
                            </span>
                          ) : row.parity === false ? (
                            <span className="ck-pill ck-pill-danger" style={{ fontSize: 9.5 }}>
                              FAIL
                            </span>
                          ) : (
                            <span className="ck-pill ck-pill-muted" style={{ fontSize: 9.5 }}>
                              PENDING
                            </span>
                          )}
                        </td>
                        <td className="ck-mono" style={{ fontSize: 10.5, color: '#475569' }}>
                          {row.status || 'selected'}
                        </td>
                      </tr>
                    );
                  })}
                </tbody>
              </table>
            </div>
          )}
        </div>
      )}
    </div>
  );
}
