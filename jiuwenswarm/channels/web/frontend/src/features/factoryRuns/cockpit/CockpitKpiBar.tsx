import type { CockpitSnapshot } from './cockpitApi';
import { capabilityBadgeMeta, type CockpitLoopTab } from './cockpitModel';

interface CockpitKpiBarProps {
  snapshot: CockpitSnapshot | null;
  activeStepLabel: string;
  activeGenLabel: string;
  repoFactoryPct?: number | null;
  onNavigate: (tab: CockpitLoopTab) => void;
}

export function CockpitKpiBar({
  snapshot,
  activeStepLabel,
  activeGenLabel,
  repoFactoryPct = null,
  onNavigate,
}: CockpitKpiBarProps) {
  const ie1h = snapshot?.kpi.ie_per_hour.window_1h.ie_per_hour ?? 0;
  const ie24h = snapshot?.kpi.ie_per_hour.window_24h.ie_per_hour ?? 0;
  const deliveredTotal = snapshot?.kpi.factory.delivery_count ?? 0;
  const sealedTotal = snapshot?.kpi.factory.sealed_release_count ?? 0;
  const validTotal = snapshot?.kpi.ie_per_hour.total.valid_count ?? 0;

  const scorecard = snapshot?.live_benchmark.latest_scorecard;
  const decodeDim = scorecard?.dimensions.decode;
  const ttftDim = scorecard?.dimensions.ttft;
  const decodeMeasured = Boolean(decodeDim?.measured && decodeDim.pct !== null);
  const ttftMeasured = Boolean(ttftDim?.measured);

  const labKpi = snapshot?.kpi.lab;
  const labBadge = capabilityBadgeMeta(labKpi?.status ?? 'degraded_offline');
  const measuredPoints = (snapshot?.live_benchmark.series ?? []).filter((p) => p.measured);
  const latestMeasured = measuredPoints.length > 0 ? measuredPoints[measuredPoints.length - 1] : null;
  const memDim = latestMeasured?.dimensions.mem;
  const latestGuardBlocked = Boolean(latestMeasured && (!latestMeasured.guard_passed || memDim?.guard_failed));
  const blockedCount = measuredPoints.filter((p) => !p.guard_passed).length;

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

      {/* 2. Primary Decode & TTFT Roofline (No Single Composite Score) */}
      <button
        type="button"
        className="ck-kpi-card is-clickable"
        style={{ borderTop: '3px solid #b91c1c' }}
        onClick={() => onNavigate('benchmark')}
        data-testid="kpi-card-roofline"
      >
        <div className="ck-kpi-top">
          <span>ROOFLINE · DECODE &amp; TTFT</span>
          <span className="ck-pill ck-pill-bench" style={{ padding: '1px 7px', fontSize: 9.5 }}>
            {ttftMeasured && ttftDim ? `TTFT ${ttftDim.raw_display}` : 'AWAITING LAB'}
          </span>
        </div>
        <div className="ck-kpi-val" style={{ color: '#991b1b' }}>
          {decodeMeasured && decodeDim ? decodeDim.raw_display : '—'}{' '}
          <span style={{ fontSize: 12, fontWeight: 700, color: '#64748b' }}>
            {decodeMeasured && decodeDim && decodeDim.pct !== null
              ? `(${(decodeDim.pct / 100).toFixed(2)}× roof)`
              : 'Awaiting Lab'}
          </span>
        </div>
        <div className="ck-kpi-sub">
          {repoFactoryPct !== null
            ? `Track B x86 ${repoFactoryPct.toFixed(0)}% DDR5 · Open Dual Log-Log Roofline →`
            : 'Dual Log-Log Roofline + 4 Gates · Open Live Benchmarking →'}
        </div>
      </button>

      {/* 3. Hardware Guard · Spark GB10 */}
      <button
        type="button"
        className="ck-kpi-card is-clickable"
        style={{ borderTop: `3px solid ${latestGuardBlocked ? '#dc2626' : '#059669'}` }}
        onClick={() => onNavigate('lab')}
        data-testid="kpi-card-lab"
      >
        <div className="ck-kpi-top">
          <span>HARDWARE GUARD · SPARK GB10</span>
          {memDim?.measured ? (
            <span
              className="ck-mono"
              style={{ color: latestGuardBlocked ? '#dc2626' : '#059669', fontWeight: 800 }}
            >
              {latestGuardBlocked ? '✗ BLOCKED' : '● swap=0'}
            </span>
          ) : (
            <span className={`ck-pill ${labBadge.pillClass}`} style={{ padding: '1px 7px', fontSize: 9.5 }}>
              {labBadge.label}
            </span>
          )}
        </div>
        <div className="ck-kpi-val" style={{ color: latestGuardBlocked ? '#dc2626' : '#047857' }}>
          {memDim?.measured && typeof memDim.raw_value === 'number' ? (
            <>
              {memDim.raw_value.toFixed(1)} GiB{' '}
              <span style={{ fontSize: 12, fontWeight: 600, color: '#64748b' }}>/ 108G cap</span>
            </>
          ) : (
            <>
              {labKpi?.reported_valid_count ?? validTotal}{' '}
              <span style={{ fontSize: 12, fontWeight: 600, color: '#64748b' }}>Verified · Mem N/A</span>
            </>
          )}
        </div>
        <div className="ck-kpi-sub">
          0 self-graded ·{' '}
          {latestGuardBlocked
            ? 'Exceeded 108G guard — vetoed ✗'
            : blockedCount > 0
              ? `${blockedCount} blocked · SHA-256 custody`
              : `Queue ${labKpi?.queue_depth ?? 0} · SHA-256 custody`}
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
              <span style={{ fontSize: 13, color: '#d97706' }}>Fix Ready</span>
            </>
          ) : (
            <>
              0 <span style={{ fontSize: 13, color: '#64748b' }}>Pending</span>
            </>
          )}
        </div>
        <div className="ck-kpi-sub">
          Mode: {rsiKpi?.mode ?? 'Manual'} · {rsiKpi?.diagnosis_count ?? 0} diag ·{' '}
          {typeof tokensLeft === 'number'
            ? `${tokensLeft.toLocaleString()} tok left`
            : 'Budget N/A'}
        </div>
      </button>
    </div>
  );
}
