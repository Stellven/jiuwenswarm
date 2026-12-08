import type { CockpitSnapshot } from './cockpitApi';
import { capabilityBadgeMeta, type CockpitLoopTab } from './cockpitModel';

interface CockpitKpiBarProps {
  snapshot: CockpitSnapshot | null;
  activeStepLabel: string;
  activeGenLabel: string;
  onNavigate: (tab: CockpitLoopTab) => void;
}

export function CockpitKpiBar({
  snapshot,
  activeStepLabel,
  activeGenLabel,
  onNavigate,
}: CockpitKpiBarProps) {
  const ie1h = snapshot?.kpi.ie_per_hour.window_1h.ie_per_hour ?? 0;
  const ie24h = snapshot?.kpi.ie_per_hour.window_24h.ie_per_hour ?? 0;
  const deliveredTotal = snapshot?.kpi.factory.delivery_count ?? 0;
  const sealedTotal = snapshot?.kpi.factory.sealed_release_count ?? 0;
  const validTotal = snapshot?.kpi.ie_per_hour.total.valid_count ?? 0;

  const scorecard = snapshot?.live_benchmark.latest_scorecard;
  const compositePct = scorecard?.composite_pct ?? null;
  const headroomPct = scorecard?.headroom_pct ?? null;
  const deltaPct = scorecard?.delta_pct ?? null;
  const deltaStr =
    compositePct === null
      ? 'Awaiting Lab'
      : deltaPct === null
        ? 'Baseline'
        : deltaPct >= 0
          ? `↑ +${deltaPct.toFixed(1)}pt`
          : `↓ ${deltaPct.toFixed(1)}pt`;

  const labKpi = snapshot?.kpi.lab;
  const labBadge = capabilityBadgeMeta(labKpi?.status ?? 'degraded_offline');
  const blockedCount = (snapshot?.live_benchmark.series ?? []).filter((p) => !p.guard_passed && p.measured).length;

  const rsiKpi = snapshot?.kpi.rsi;
  const rsiBadge = capabilityBadgeMeta(rsiKpi?.status ?? 'degraded_offline');
  const pendingApprovals = rsiKpi?.pending_approvals ?? 0;
  const tokensLeft = rsiKpi?.codex_tokens_remaining;

  return (
    <div className="ck-kpi-grid-4" data-testid="cockpit-kpi-bar">
      {/* 1. Verified Velocity · IE/h */}
      <button
        type="button"
        className="ck-kpi-card is-clickable"
        style={{ borderTop: '3px solid #2563eb' }}
        onClick={() => onNavigate('factory')}
        data-testid="kpi-card-velocity"
      >
        <div className="ck-kpi-top">
          <span>VERIFIED VELOCITY · IE/h</span>
          <span className="ck-mono" style={{ color: '#059669' }}>
            24h: {ie24h.toFixed(2)}
          </span>
        </div>
        <div className="ck-kpi-val" style={{ color: '#1d4ed8' }}>
          {ie1h.toFixed(1)}{' '}
          <span style={{ fontSize: 13, fontWeight: 600, color: '#64748b' }}>IE/h</span>
        </div>
        <div className="ck-kpi-sub">
          {sealedTotal} sealed · {deliveredTotal} delivered · {activeGenLabel} ({activeStepLabel})
        </div>
      </button>

      {/* 2. Benchmark vs Roofline */}
      <button
        type="button"
        className="ck-kpi-card is-clickable"
        style={{ borderTop: '3px solid #0284c7' }}
        onClick={() => onNavigate('benchmark')}
        data-testid="kpi-card-roofline"
      >
        <div className="ck-kpi-top">
          <span>BENCHMARK vs ROOFLINE</span>
          <span className="ck-pill ck-pill-amber" style={{ padding: '1px 7px', fontSize: 9.5 }}>
            {headroomPct !== null ? `${headroomPct.toFixed(1)}% HEADROOM` : 'AWAITING LAB'}
          </span>
        </div>
        <div className="ck-kpi-val" style={{ color: '#0369a1' }}>
          {compositePct !== null ? `${compositePct.toFixed(1)}%` : '—'}{' '}
          <span
            style={{
              fontSize: 12,
              fontWeight: 700,
              color: deltaPct !== null && deltaPct < 0 ? '#dc2626' : '#059669',
            }}
          >
            {deltaStr}
          </span>
        </div>
        <div className="ck-kpi-sub">
          {scorecard?.measured_dimension_count
            ? `${scorecard.measured_dimension_count}/5 metrics measured · Open Live Benchmarking →`
            : 'Reuses Lab report.json · Open Live Benchmarking →'}
        </div>
      </button>

      {/* 3. Independent Hardware Truth */}
      <button
        type="button"
        className="ck-kpi-card is-clickable"
        style={{ borderTop: '3px solid #059669' }}
        onClick={() => onNavigate('lab')}
        data-testid="kpi-card-lab"
      >
        <div className="ck-kpi-top">
          <span>INDEPENDENT HARDWARE TRUTH</span>
          <span className={`ck-pill ${labBadge.pillClass}`} style={{ padding: '1px 7px', fontSize: 9.5 }}>
            {labBadge.label}
          </span>
        </div>
        <div className="ck-kpi-val" style={{ color: '#047857' }}>
          {labKpi?.reported_valid_count ?? validTotal}{' '}
          <span style={{ fontSize: 12, fontWeight: 600, color: '#64748b' }}>Verified</span>
        </div>
        <div className="ck-kpi-sub">
          Queue {labKpi?.queue_depth ?? 0} · Running {labKpi?.running_count ?? 0} ·{' '}
          {blockedCount > 0 ? `${blockedCount} guard blocked` : '0 self-graded'}
        </div>
      </button>

      {/* 4. Zero-Trust Evolution */}
      <button
        type="button"
        className="ck-kpi-card is-clickable"
        style={{ borderTop: '3px solid #7c3aed' }}
        onClick={() => onNavigate('rsi')}
        data-testid="kpi-card-rsi"
      >
        <div className="ck-kpi-top">
          <span>ZERO-TRUST EVOLUTION</span>
          <span className={`ck-pill ${rsiBadge.pillClass}`} style={{ padding: '1px 7px', fontSize: 9.5 }}>
            {rsiKpi?.autonomy_level ?? 'A0'} · {rsiBadge.label}
          </span>
        </div>
        <div className="ck-kpi-val" style={{ color: '#6d28d9' }}>
          {pendingApprovals > 0 ? (
            <>
              {pendingApprovals}{' '}
              <span style={{ fontSize: 13, color: '#d97706' }}>Pending</span>
            </>
          ) : (
            <>
              {rsiKpi?.diagnosis_count ?? 0}{' '}
              <span style={{ fontSize: 13, color: '#64748b' }}>Diagnoses</span>
            </>
          )}
        </div>
        <div className="ck-kpi-sub">
          Mode: {rsiKpi?.mode ?? 'Manual'} ·{' '}
          {typeof tokensLeft === 'number'
            ? `${tokensLeft.toLocaleString()} tok left`
            : 'Operator token budget N/A'}
        </div>
      </button>
    </div>
  );
}
