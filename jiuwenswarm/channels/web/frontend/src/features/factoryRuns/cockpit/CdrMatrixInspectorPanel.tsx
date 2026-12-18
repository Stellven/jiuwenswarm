import { useEffect, useMemo, useState } from 'react';
import {
  cockpitApi,
  type CdrMatrixRow,
  type CdrWaveSummary,
  type WaveCdrReportPayload,
} from './cockpitApi';
import { matchesBenchmarkScope, type HardwareModelProfileSpec } from './cockpitModel';
import { CdrHeatmapReveal } from './CdrHeatmapReveal';

const MATRIX_PAGE_SIZES = [25, 50, 100] as const;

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
    return [...matching, ...others];
  }, [waves, activeProfile]);
  const [selectedWaveId, setSelectedWaveId] = useState<string>('');
  const [report, setReport] = useState<WaveCdrReportPayload | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [showRejections, setShowRejections] = useState<boolean>(false);
  const [pageOffset, setPageOffset] = useState<number>(0);
  const [pageLimit, setPageLimit] = useState<number>(25);
  const [pagedRows, setPagedRows] = useState<CdrMatrixRow[] | null>(null);
  const [pagedTotal, setPagedTotal] = useState<number | null>(null);
  const [pageLoading, setPageLoading] = useState<boolean>(false);

  const liveWaves = useMemo(
    () => scopedWaves.filter((w) => !w.historical && w.status === 'running'),
    [scopedWaves],
  );
  const historicalWaves = useMemo(
    () => scopedWaves.filter((w) => w.historical || w.status !== 'running'),
    [scopedWaves],
  );

  const effectiveWaveId = useMemo(() => {
    if (scopedWaves.length === 0) return '';
    if (selectedWaveId && scopedWaves.some((w) => w.wave_id === selectedWaveId)) {
      return selectedWaveId;
    }
    if (liveWaves.length > 0) {
      return liveWaves[liveWaves.length - 1].wave_id;
    }
    const nonHist = scopedWaves.filter((w) => !w.historical);
    const matching = (nonHist.length > 0 ? nonHist : scopedWaves).filter((w) => matchesBenchmarkScope(w, activeProfile));
    const pool = matching.length > 0 ? matching : nonHist.length > 0 ? nonHist : scopedWaves;
    return pool[pool.length - 1].wave_id;
  }, [activeProfile, liveWaves, scopedWaves, selectedWaveId]);

  const activeWaveIndex = useMemo(
    () => scopedWaves.findIndex((w) => w.wave_id === effectiveWaveId),
    [scopedWaves, effectiveWaveId],
  );
  const activeWave = activeWaveIndex >= 0 ? scopedWaves[activeWaveIndex] : null;

  useEffect(() => {
    setPageOffset(0);
    setPagedRows(null);
    setPagedTotal(null);
  }, [effectiveWaveId]);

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

  useEffect(() => {
    if (!effectiveWaveId) {
      setPagedRows(null);
      setPagedTotal(null);
      return;
    }
    const ctrl = new AbortController();
    setPageLoading(true);
    cockpitApi
      .fetchWaveMatrix(effectiveWaveId, { offset: pageOffset, limit: pageLimit, signal: ctrl.signal })
      .then((page) => {
        if (!ctrl.signal.aborted) {
          setPagedRows(page.matrix);
          setPagedTotal(page.total);
          setPageLoading(false);
        }
      })
      .catch(() => {
        if (!ctrl.signal.aborted) {
          // Graceful fallback to local report.matrix slicing when /matrix endpoint is unavailable
          setPagedRows(null);
          setPagedTotal(null);
          setPageLoading(false);
        }
      });
    return () => ctrl.abort();
  }, [effectiveWaveId, pageLimit, pageOffset]);

  const funnel = report?.funnel;
  const eff = report?.effectiveness;
  const patchCount = useMemo(() => {
    if (funnel?.patch_count != null) return funnel.patch_count;
    if (!report?.slots?.length) return funnel?.unique_source_builds ?? null;
    let count = 0;
    for (const slot of report.slots) {
      for (const opt of slot.options ?? []) {
        const name = typeof opt === 'string' ? opt : opt.name;
        if (!['', 'stock', 'base', 'default'].includes((name || '').trim().toLowerCase())) {
          count += 1;
        }
      }
    }
    return count || funnel?.unique_source_builds || null;
  }, [funnel?.patch_count, funnel?.unique_source_builds, report?.slots]);

  if (scopedWaves.length === 0) {
    return null;
  }

  const isNative = report?.source === 'cdr_report';
  const isLiveWave = !activeWave?.historical && (activeWave?.status === 'running' || report?.status === 'running');
  const fullMatrixCount = Math.max(
    pagedTotal ?? 0,
    report?.total_matrix ?? 0,
    report?.matrix.length ?? 0,
  );
  const totalCandidatesCount = Math.max(activeWave?.total_candidates ?? 0, fullMatrixCount);
  const visibleMatrixRows =
    pagedRows ?? (report?.matrix ? report.matrix.slice(pageOffset, pageOffset + pageLimit) : []);
  const pageStart = fullMatrixCount === 0 ? 0 : pageOffset + 1;
  const pageEnd = Math.min(fullMatrixCount, pageOffset + visibleMatrixRows.length);
  const totalPages = Math.max(1, Math.ceil(fullMatrixCount / pageLimit));
  const currentPage = Math.min(totalPages, Math.floor(pageOffset / pageLimit) + 1);
  const ledgerAndMemRejected =
    funnel && (funnel.rejected_ledger != null || funnel.rejected_memory != null)
      ? (funnel.rejected_ledger ?? 0) + (funnel.rejected_memory ?? 0)
      : null;
  const funnelBarPct = (count: number | null | undefined): number => {
    if (!funnel || !funnel.raw_total || count == null) return 0;
    return Math.max(8, Math.min(100, Math.round((count / funnel.raw_total) * 100)));
  };

  return (
    <div
      className="ck-card"
      style={{ borderLeft: '4px solid #7c3aed', padding: '14px 16px' }}
      data-testid="cdr-matrix-inspector-panel"
    >
      <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 8, marginBottom: 10 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span>CDR Pre-Compile Filter Funnel &amp; Predicted-vs-Actual Reveal</span>
          <span
            className={`ck-pill ${isLiveWave ? 'ck-pill-l2' : 'ck-pill-muted'} ck-mono`}
            style={{
              fontSize: 10,
              fontWeight: 700,
              ...(isLiveWave ? { background: '#dcfce7', color: '#166534', border: '1px solid #86efac' } : {}),
            }}
            data-testid="cdr-wave-freshness-badge"
          >
            {isLiveWave ? '● LIVE WAVE' : 'HISTORICAL WAVE'}
          </span>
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
            {liveWaves.length > 0 && (
              <optgroup label="● Active / Live Waves">
                {[...liveWaves].reverse().map((w) => (
                  <option key={w.wave_id} value={w.wave_id}>
                    [LIVE] {w.display_title || w.label || w.wave_id} ({w.dimension_shape || `${w.total_candidates ?? w.candidates.length} cands`})
                  </option>
                ))}
              </optgroup>
            )}
            {historicalWaves.length > 0 && (
              <optgroup label="Historical Waves (Archived)">
                {[...historicalWaves].reverse().map((w) => (
                  <option key={w.wave_id} value={w.wave_id}>
                    [HIST] {w.display_title || w.label || w.wave_id} ({w.dimension_shape || `${w.total_candidates ?? w.candidates.length} cands`})
                  </option>
                ))}
              </optgroup>
            )}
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
          {!isLiveWave && activeWave && (
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                flexWrap: 'wrap',
                gap: 6,
                padding: '6px 10px',
                borderRadius: 7,
                border: '1px solid #cbd5e1',
                background: '#f8fafc',
                fontSize: 10.8,
                color: '#475569',
              }}
              data-testid="cdr-historical-separation-banner"
            >
              <span>
                <strong>Historical Wave View:</strong> Inspecting archived wave{' '}
                <code className="ck-mono">{activeWave.wave_id}</code>
                {activeWave.updated_at_iso ? ` (${activeWave.updated_at_iso.slice(0, 16).replace('T', ' ')} UTC)` : ''}{' '}
                — metrics below are historical, not a currently running wave.
              </span>
              {liveWaves.length > 0 && (
                <button
                  type="button"
                  className="ck-sub-btn on-l2"
                  style={{ fontSize: 10.2, padding: '2px 8px' }}
                  onClick={() => setSelectedWaveId(liveWaves[liveWaves.length - 1].wave_id)}
                >
                  Jump to Live Wave →
                </button>
              )}
            </div>
          )}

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
            <strong>Combinatorial Scheduler Flow:</strong> Sealed CC <strong># Patches</strong> multiply across{' '}
            <code>C × D × R</code> slots into <strong># Combinations</strong>, then pass through{' '}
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
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#1e3a8a' }} data-testid="cdr-funnel-patches-count">
                {patchCount ?? '—'}
              </div>
              <div style={{ height: 4, borderRadius: 999, background: '#bfdbfe', margin: '4px 0' }}>
                <div style={{ width: '100%', height: '100%', borderRadius: 999, background: '#2563eb' }} />
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: '#1d4ed8' }}>
                Across {report.slots.length} CDR slots
              </div>
            </div>

            <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-combinations">
              <div style={{ fontSize: 10, color: '#64748b', textTransform: 'uppercase', fontWeight: 700 }}>
                # Combinations
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#0f172a' }} data-testid="cdr-funnel-raw-count">
                {funnel.raw_total}
              </div>
              <div style={{ height: 4, borderRadius: 999, background: '#e2e8f0', margin: '4px 0' }}>
                <div style={{ width: '100%', height: '100%', borderRadius: 999, background: '#64748b' }} />
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: '#64748b' }}>
                Shape: {report.dimension_shape || 'C × D × R'}
              </div>
            </div>

            <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-filter-1">
              <div style={{ fontSize: 10, color: '#64748b', textTransform: 'uppercase', fontWeight: 700 }}>
                1st Filter · Trait Admissibility
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#0f172a' }} data-testid="cdr-funnel-traits-count">
                {funnel.after_traits ?? '—'}
              </div>
              <div style={{ height: 4, borderRadius: 999, background: '#e2e8f0', margin: '4px 0' }}>
                <div style={{ width: `${funnelBarPct(funnel.after_traits)}%`, height: '100%', borderRadius: 999, background: '#d97706' }} />
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: funnel.rejected_traits ? '#b45309' : '#64748b' }}>
                {funnel.rejected_traits != null ? `-${funnel.rejected_traits} incompatible` : 'Pre-CDR wave'}
              </div>
            </div>

            <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-filter-2">
              <div style={{ fontSize: 10, color: '#64748b', textTransform: 'uppercase', fontWeight: 700 }}>
                2nd Filter · Tactics Ledger
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#0f172a' }} data-testid="cdr-funnel-ledger-count">
                {funnel.after_ledger ?? '—'}
              </div>
              <div style={{ height: 4, borderRadius: 999, background: '#e2e8f0', margin: '4px 0' }}>
                <div style={{ width: `${funnelBarPct(funnel.after_ledger)}%`, height: '100%', borderRadius: 999, background: '#ea580c' }} />
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: ledgerAndMemRejected ? '#b45309' : '#64748b' }}>
                {ledgerAndMemRejected != null ? `-${ledgerAndMemRejected} pruned` : 'Pre-CDR wave'}
              </div>
            </div>

            <div style={{ background: '#f5f3ff', border: '1px solid #ddd6fe', borderRadius: 8, padding: '8px 10px' }} data-testid="cdr-funnel-filter-3">
              <div style={{ fontSize: 10, color: '#6d28d9', textTransform: 'uppercase', fontWeight: 700 }}>
                3rd Filter · Roofline + RSI Top-K
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#5b21b6' }} data-testid="cdr-funnel-topk-count">
                {funnel.selected_top_k} / {report.deliveries_budget}
              </div>
              <div style={{ height: 4, borderRadius: 999, background: '#ddd6fe', margin: '4px 0' }}>
                <div style={{ width: `${funnelBarPct(funnel.selected_top_k)}%`, height: '100%', borderRadius: 999, background: '#7c3aed' }} />
              </div>
              <div className="ck-mono" style={{ fontSize: 10, color: '#6d28d9' }}>
                {eff.filtered_out_combos} filtered before Lab
              </div>
            </div>

            <div style={{ background: '#ecfdf5', border: '1px solid #a7f3d0', borderRadius: 8, padding: '8px 10px' }}>
              <div style={{ fontSize: 10, color: '#047857', textTransform: 'uppercase', fontWeight: 700 }}>
                Compile-Once Dedup
              </div>
              <div className="ck-mono" style={{ fontSize: 18, fontWeight: 800, color: '#065f46' }}>
                {funnel.unique_source_builds} builds
              </div>
              <div style={{ height: 4, borderRadius: 999, background: '#a7f3d0', margin: '4px 0' }}>
                <div style={{ width: `${funnelBarPct(funnel.unique_source_builds)}%`, height: '100%', borderRadius: 999, background: '#059669' }} />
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
            {(funnel.rejection_samples ?? []).length > 0 && (
              <button
                type="button"
                className="ck-btn ck-btn-ghost"
                style={{ marginLeft: 'auto', padding: '2px 8px', fontSize: 11 }}
                onClick={() => setShowRejections((v) => !v)}
              >
                {showRejections ? 'Hide' : 'Show'} {(funnel.rejection_samples ?? []).length} Rejection Samples
              </button>
            )}
          </div>

          {showRejections && (funnel.rejection_samples ?? []).length > 0 && (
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
                  {(funnel.rejection_samples ?? []).slice(0, 12).map((rej, idx) => (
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

          {/* 3.5. Scene 5: Predicted vs Actual C x (D x R) 2D Heatmap Reveal & Round N+1 Promotion */}
          <CdrHeatmapReveal
            report={report}
            activeWave={activeWave}
            roundIndex={activeWaveIndex >= 0 ? activeWaveIndex + 1 : 1}
          />

          {/* 4. Predicted vs. Actual Matrix Table (Paginated across all up to 4096 rows) */}
          {fullMatrixCount > 0 && (
            <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
              <div
                style={{
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  flexWrap: 'wrap',
                  gap: 8,
                  padding: '6px 10px',
                  borderRadius: 7,
                  border: '1px solid #e2e8f0',
                  background: '#f8fafc',
                  fontSize: 11,
                }}
                data-testid="cdr-matrix-pagination"
              >
                <div className="ck-mono" style={{ color: '#334155' }} data-testid="cdr-matrix-pagination-summary">
                  Showing <strong>{pageStart}–{pageEnd}</strong> of <strong>{fullMatrixCount}</strong> matrix rows
                  {totalCandidatesCount > 0 && (
                    <> · <span data-testid="cdr-matrix-total-candidates">{totalCandidatesCount} total candidates</span></>
                  )}
                  {pageLoading ? ' · Loading page…' : ''}
                </div>
                <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                  <label style={{ display: 'inline-flex', alignItems: 'center', gap: 4, color: '#475569' }}>
                    <span>Rows:</span>
                    <select
                      aria-label="Matrix page size"
                      data-testid="cdr-matrix-page-size"
                      value={pageLimit}
                      onChange={(e) => {
                        const nextLimit = Number(e.target.value) || 25;
                        setPageLimit(nextLimit);
                        setPageOffset(0);
                      }}
                      style={{ fontSize: 10.8, padding: '2px 5px', borderRadius: 5, border: '1px solid #cbd5e1', background: '#fff' }}
                    >
                      {MATRIX_PAGE_SIZES.map((sz) => (
                        <option key={sz} value={sz}>
                          {sz}
                        </option>
                      ))}
                    </select>
                  </label>
                  <button
                    type="button"
                    className="ck-btn ck-btn-ghost"
                    style={{ padding: '2px 8px', fontSize: 10.8 }}
                    disabled={pageOffset === 0 || pageLoading}
                    onClick={() => setPageOffset((prev) => Math.max(0, prev - pageLimit))}
                    data-testid="cdr-matrix-prev-page"
                  >
                    ← Prev
                  </button>
                  <span className="ck-mono" style={{ color: '#475569', fontSize: 10.6 }} data-testid="cdr-matrix-page-indicator">
                    Page {currentPage} / {totalPages}
                  </span>
                  <button
                    type="button"
                    className="ck-btn ck-btn-ghost"
                    style={{ padding: '2px 8px', fontSize: 10.8 }}
                    disabled={pageOffset + pageLimit >= fullMatrixCount || pageLoading}
                    onClick={() => setPageOffset((prev) => prev + pageLimit)}
                    data-testid="cdr-matrix-next-page"
                  >
                    Next →
                  </button>
                </div>
              </div>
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
                  {visibleMatrixRows.map((row) => {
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
            </div>
          )}
        </div>
      )}
    </div>
  );
}
