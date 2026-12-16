import { cockpitApi, type CockpitSnapshot } from './cockpitApi';
import {
  benchmarkSourceLabel,
  benchmarkWaveLabel,
  bestWaveBenchmark,
  capabilityBadgeMeta,
  clientTtftValue,
  labQueueSummary,
  resolveActiveHardwareProfile,
  scopedLabSeries,
  scopedWaveCandidates,
  type CockpitLoopTab,
} from './cockpitModel';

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

  const resolvedHw = resolveActiveHardwareProfile(snapshot);
  const activeProfile = resolvedHw.profile;
  const isBluezoneSm89 = activeProfile.id === 'bluezone-sm89';

  const profileWaves = snapshot?.cdr_waves?.waves ?? [];
  const waveBenchmark = isBluezoneSm89 ? bestWaveBenchmark(
    profileWaves.flatMap((wave) => scopedWaveCandidates(wave, activeProfile).map((candidate) => ({ wave, candidate }))), (row) => row.candidate,
  ) : null;
  const bestWaveCandidate = waveBenchmark?.candidate;
  const waveTtft = clientTtftValue(bestWaveCandidate?.ttft_ms, bestWaveCandidate?.ttft_provenance);
  const waveSource = bestWaveCandidate?.benchmark_provenance;

  const measuredPoints = scopedLabSeries(snapshot, activeProfile).filter((point) => point.measured);
  const latestMeasured = measuredPoints.at(-1);
  const scorecard = latestMeasured;
  const decodeDim = scorecard?.dimensions.decode;
  const ttftDim = scorecard?.dimensions.ttft;
  const decodeMeasured = Boolean(decodeDim?.measured && decodeDim.pct !== null);
  const ttftMeasured = ttftDim?.measured && clientTtftValue(ttftDim.raw_value, ttftDim.provenance) !== null;

  const labKpi = snapshot?.kpi.lab;
  const queue = labQueueSummary(snapshot);
  const labBadge = capabilityBadgeMeta(labKpi?.status ?? 'degraded_offline');
  const memDim = latestMeasured?.dimensions.mem;
  const waveVram = bestWaveCandidate?.vram_peak_mib ?? null;
  const waveVramExceeded = isBluezoneSm89 && waveVram !== null && waveVram > activeProfile.memoryCapValue;
  const latestGuardBlocked = isBluezoneSm89
    ? Boolean(waveVramExceeded)
    : Boolean(latestMeasured && (!latestMeasured.guard_passed || memDim?.guard_failed));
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

      {/* 2. Primary Decode & TTFT Roofline (Data-Driven Active Hardware & Model Profile) */}
      <div className="ck-kpi-benchmark">
        <button
          type="button"
          className="ck-kpi-card is-clickable"
          style={{ borderTop: '3px solid #b91c1c' }}
          onClick={() => onNavigate('benchmark')}
          data-testid="kpi-card-roofline"
        >
          <div className="ck-kpi-top">
            <span>ROOFLINE · {activeProfile.shortName}</span>
            <span className="ck-pill ck-pill-bench" style={{ padding: '1px 7px', fontSize: 9.5 }}>
              {isBluezoneSm89 && bestWaveCandidate
                ? waveTtft !== null ? `Client TTFT ${waveTtft.toFixed(2)} ms` : 'Client TTFT unavailable'
                : ttftMeasured && ttftDim
                  ? `TTFT ${ttftDim.raw_display}`
                  : 'AWAITING LAB'}
            </span>
          </div>
          <div className="ck-kpi-val" style={{ color: '#991b1b' }}>
            {isBluezoneSm89 && bestWaveCandidate ? (
              <>
                {bestWaveCandidate.decode_tok_s?.toFixed(2)} tok/s{' '}
                <span style={{ fontSize: 12, fontWeight: 700, color: '#059669', whiteSpace: 'nowrap' }}>
                  {bestWaveCandidate.speedup_x !== null
                    ? `(${bestWaveCandidate.speedup_x.toFixed(3)}× stock)`
                    : `(${bestWaveCandidate.quant})`}
                </span>
              </>
            ) : (
              <>
                {decodeMeasured && decodeDim ? decodeDim.raw_display : '—'}{' '}
                <span style={{ fontSize: 12, fontWeight: 700, color: '#64748b' }}>
                  {decodeMeasured && decodeDim && decodeDim.pct !== null
                    ? `(${(decodeDim.pct / 100).toFixed(2)}× roof)`
                    : 'Awaiting Lab'}
                </span>
              </>
            )}
          </div>
          <div className="ck-kpi-sub">
            {isBluezoneSm89 && bestWaveCandidate
              ? `${benchmarkSourceLabel(waveSource)} · ${profileWaves.length} C×D×R ${profileWaves.length === 1 ? 'wave' : 'waves'} · Open Rooflines →`
              : repoFactoryPct !== null
                ? `Track B x86 ${repoFactoryPct.toFixed(0)}% DDR5 · Open Dual Log-Log Roofline →`
                : `${activeProfile.modelLabel.split(' ')[0]} · Open Dual Log-Log Roofline →`}
          </div>
        </button>
        {waveBenchmark && waveSource?.receipt && waveSource.row != null && (
          <a className="ck-benchmark-source" target="_blank" rel="noreferrer"
            data-testid="factory-runs-overview-benchmark-source"
            href={cockpitApi.waveArtifactUrl(waveBenchmark.wave.wave_id, waveSource.receipt, waveSource.row)}>
            {benchmarkWaveLabel(waveBenchmark.wave.wave_id, waveBenchmark.wave.label)} · {waveBenchmark.candidate.id}
          </a>
        )}
      </div>

      {/* 3. Hardware Guard (Data-Driven Discrete VRAM vs Unified RAM) */}
      <button
        type="button"
        className="ck-kpi-card is-clickable"
        style={{ borderTop: `3px solid ${latestGuardBlocked ? '#dc2626' : '#059669'}` }}
        onClick={() => onNavigate('lab')}
        data-testid="kpi-card-lab"
      >
        <div className="ck-kpi-top">
          <span>HARDWARE GUARD · {activeProfile.shortName}</span>
          {isBluezoneSm89 ? (
            <span
              className="ck-mono"
              style={{ color: latestGuardBlocked ? '#dc2626' : '#059669', fontWeight: 800 }}
            >
              {latestGuardBlocked ? '✗ VRAM CAP' : '● sm_89 VRAM'}
            </span>
          ) : memDim?.measured ? (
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
          {isBluezoneSm89 ? (
            waveVram !== null ? (
              <>
                {Math.round(waveVram).toLocaleString()} MiB{' '}
                <span style={{ fontSize: 12, fontWeight: 600, color: '#64748b' }}>
                  / {activeProfile.memoryCapValue.toLocaleString()} MiB
                </span>
              </>
            ) : (
              <>
                Unavailable{' '}
                <span style={{ fontSize: 12, fontWeight: 600, color: '#64748b' }}>
                  {activeProfile.memoryCapValue.toLocaleString()} MiB cap per card
                </span>
              </>
            )
          ) : memDim?.measured && typeof memDim.raw_value === 'number' ? (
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
        <div className="ck-kpi-sub" data-testid="factory-runs-lab-kpi-summary">
          {isBluezoneSm89
            ? `2× RTX 4080 SUPER · 736 GB/s GDDR6X · ${queue.label}`
            : latestGuardBlocked
              ? 'Exceeded 108G guard — vetoed ✗'
              : blockedCount > 0
                ? `0 self-graded · ${blockedCount} blocked · SHA-256 custody`
                : `0 self-graded · ${queue.label} · SHA-256 custody`}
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
