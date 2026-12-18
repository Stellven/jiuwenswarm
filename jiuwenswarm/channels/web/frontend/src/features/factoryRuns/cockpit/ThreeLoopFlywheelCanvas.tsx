import { cockpitHref } from '../softwareFactoryNav';
import type { CockpitLineage, CockpitSnapshot, LiveBenchmarkPoint } from './cockpitApi';
import {
  E2E_STEPS,
  activeContinuousCampaign,
  formatHumanMachineId,
  labQueueSummary,
  shortSha,
  type CockpitLoopTab,
} from './cockpitModel';

interface ThreeLoopFlywheelCanvasProps {
  snapshot: CockpitSnapshot | null;
  selectedPoint: LiveBenchmarkPoint | null;
  selectedLineage: CockpitLineage | null;
  activeStep: number;
  completedStep: number;
  paused: boolean;
  onSelectStep: (stepIdx: number) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
}

export function ThreeLoopFlywheelCanvas({
  snapshot,
  selectedPoint,
  selectedLineage,
  activeStep,
  completedStep,
  paused,
  onSelectStep,
  onNavigate,
}: ThreeLoopFlywheelCanvasProps) {
  const stepObj = E2E_STEPS[activeStep] ?? E2E_STEPS[0];
  const s = activeStep;
  const p = stepObj.loop;
  const activeArc = stepObj.arc;

  const campaign = activeContinuousCampaign(snapshot);
  const genLabel = selectedPoint?.generation_label ?? (selectedLineage ? selectedLineage.lineage_id.slice(0, 12) : 'Standby');
  const planId = selectedPoint?.plan_id ?? selectedLineage?.plan_id ?? '—';
  const releaseDigest = selectedPoint?.release_digest ?? selectedLineage?.deliveries?.[0]?.release_digest ?? null;
  const labReqId =
    selectedPoint?.lab_request_id ??
    String((selectedLineage?.lab_requests?.[0] as Record<string, unknown> | undefined)?.request_id ?? '') ??
    '';
  const reportSha =
    selectedPoint?.report_sha256 ??
    String((selectedLineage?.lab_requests?.[0] as Record<string, unknown> | undefined)?.report_sha256 ?? '') ??
    '';

  const latestCard = snapshot?.live_benchmark.latest_scorecard;
  const compositePct = selectedPoint?.composite_pct ?? latestCard?.composite_pct ?? null;
  const headroomPct = selectedPoint?.headroom_pct ?? latestCard?.headroom_pct ?? null;
  const ie1h = snapshot?.kpi.ie_per_hour.window_1h.ie_per_hour ?? 0;
  const labBlockedNow = Boolean(selectedPoint && selectedPoint.measured && !selectedPoint.guard_passed && s >= 4);

  const rsiMode = snapshot?.kpi.rsi.mode ?? 'Manual';
  const pendingApprovals = snapshot?.kpi.rsi.pending_approvals ?? 0;
  const rsiAutonomy = snapshot?.kpi.rsi.autonomy_level ?? 'A0';
  const diagKey = selectedPoint?.rsi_driver?.diagnosis_key ?? null;
  const primaryHandoff = (selectedLineage?.rsi_handoffs?.[0] ?? null) as Record<string, unknown> | null;
  const handoffState = primaryHandoff?.state ? String(primaryHandoff.state) : null;
  const handoffReason = primaryHandoff?.reason ? String(primaryHandoff.reason) : null;
  const primaryDiag = (selectedLineage?.diagnoses?.[0] ?? null) as Record<string, unknown> | null;
  const diagSummary = primaryDiag?.summary ? String(primaryDiag.summary) : selectedPoint?.rsi_driver?.summary ?? null;
  const activeFactoryRuns = snapshot?.kpi.factory.active_schedulers ?? 0;
  const isGateHeld = s === 5 && Boolean(handoffState && ['needs_evidence', 'observed', 'rejected', 'waiting_report'].includes(handoffState));

  const stepCaption = (() => {
    switch (s) {
      case 0:
        return `Intent contract (${selectedLineage?.intent_run_id ?? 'awaiting run'}) · target hardware & hard guards.`;
      case 1:
        return `Compiling executable TaskGraph (${planId}) with static & 2-Pass TLC checks.`;
      case 2:
        return `Sealing factory.release/1 (${shortSha(releaseDigest, 12)}) and handing off to Lab Manager.`;
      case 3:
        return `Lab Manager verifying Bearer role, package digest & mailbox queue (${labReqId || 'pending'}).`;
      case 4:
        return labBlockedNow
          ? `Lab Agent BLOCKED promotion on hard guard failure — triggering RSI diagnosis.`
          : compositePct !== null
            ? `Lab Agent certified ${genLabel} with a legacy RSI composite of ${compositePct.toFixed(1)}% (swap=0) — benchmark updated.`
            : `Lab Agent executing isolated hardware verification on Spark GB10.`;
      case 5:
        return handoffState
          ? `RSI Observer reconciled receipt → ${handoffState}${handoffReason ? `: ${handoffReason}` : '.'}`
          : `Air-gapped RSI Observer (network_mode: none) reconciling sealed report receipts.`;
      case 6:
        return diagSummary
          ? `RSI Orchestrator (${rsiMode}): ${diagSummary}`
          : diagKey
            ? `RSI Orchestrator anchored diagnosis ${diagKey} to verified report evidence (${rsiMode} mode).`
            : `RSI Orchestrator (${rsiAutonomy} · ${rsiMode}) monitoring Lab diagnosis inbox & opening gates.`;
      case 7:
      default:
        return `RSI Iterator private screening (rsidemo.slice) & future A2–A4 writeback contract.`;
    }
  })();

  const measuredDims = latestCard?.dimensions;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }} data-testid="cockpit-flywheel-column">
      <div className={`ck-flywheel-stage ${paused ? 'is-paused' : ''}`} data-testid="three-loop-flywheel">
        <div className="ck-flywheel-head">
          <div style={{ minWidth: 0 }}>
            <div className="ck-flywheel-title">
              LIVE INTERLOCKING FLYWHEEL · FACTORY × LAB × RSI CLOSED-LOOP SYNERGY
            </div>
            <div className="ck-flywheel-caption">
              <strong style={{ color: '#ffffff' }}>
                {genLabel} · {stepObj.title}:
              </strong>{' '}
              {stepCaption}
            </div>
          </div>
          <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexShrink: 0 }}>
            {activeFactoryRuns > 0 && (
              <button
                type="button"
                className="ck-pill"
                style={{
                  background: 'rgba(37,99,235,0.22)',
                  color: '#93c5fd',
                  borderColor: 'rgba(96,165,250,0.45)',
                  cursor: 'pointer',
                }}
                onClick={() => onNavigate('factory', 'scheduler')}
                title="View currently active Factory runs on Bluezone"
              >
                ● {activeFactoryRuns} Live Runs
              </button>
            )}
            <span
              className="ck-pill"
              style={
                isGateHeld
                  ? {
                      background: 'rgba(245,158,11,0.2)',
                      color: '#fcd34d',
                      borderColor: 'rgba(251,191,36,0.45)',
                    }
                  : {
                      background: 'rgba(16,185,129,0.18)',
                      color: '#6ee7b7',
                      borderColor: 'rgba(52,211,153,0.4)',
                    }
              }
            >
              ● Step {s + 1}/8{isGateHeld && handoffState ? ` · ${handoffState}` : ''}
            </span>
          </div>
        </div>

        <svg viewBox="0 0 820 336" width="100%" style={{ maxHeight: 372 }} xmlns="http://www.w3.org/2000/svg">
          <defs>
            <linearGradient id="ck-ring-g" x1="0%" y1="0%" x2="100%" y2="100%">
              <stop offset="0%" stopColor="#3b82f6" />
              <stop offset="50%" stopColor="#10b981" />
              <stop offset="100%" stopColor="#a855f7" />
            </linearGradient>
            <marker id="ck-m-b" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0 1 L10 5 L0 9 z" fill="#60a5fa" />
            </marker>
            <marker id="ck-m-g" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0 1 L10 5 L0 9 z" fill="#34d399" />
            </marker>
            <marker id="ck-m-p" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="7" markerHeight="7" orient="auto">
              <path d="M0 1 L10 5 L0 9 z" fill="#c084fc" />
            </marker>
            <path id="ck-path-1" d="M 262 62 Q 410 12 554 62" />
            <path id="ck-path-2" d="M 556 96 Q 410 64 266 96" />
            <path id="ck-path-3" d="M 678 168 Q 656 272 566 278" />
            <path id="ck-path-4" d="M 254 278 Q 164 272 142 172" />
          </defs>

          {/* Outer Orbit + Luminous Core Ring */}
          <ellipse cx="410" cy="166" rx="254" ry="124" fill="none" stroke="rgba(148,163,184,0.14)" strokeWidth="1.5" />
          <circle className="ck-spin-ring" cx="410" cy="166" r="74" fill="none" stroke="url(#ck-ring-g)" strokeWidth="1.4" opacity="0.35" />

          {/* Directional Signal Arcs */}
          <use
            href="#ck-path-1"
            fill="none"
            stroke="#60a5fa"
            strokeWidth={activeArc === 1 ? 3.8 : 2}
            opacity={activeArc === 1 ? 1 : 0.28}
            className={activeArc === 1 ? 'ck-arc-flow' : undefined}
            markerEnd="url(#ck-m-b)"
          />
          <use
            href="#ck-path-2"
            fill="none"
            stroke="#34d399"
            strokeWidth={activeArc === 2 ? 3.4 : 1.8}
            opacity={activeArc === 2 ? 1 : 0.26}
            className={activeArc === 2 ? 'ck-arc-flow' : undefined}
            markerEnd="url(#ck-m-g)"
          />
          <use
            href="#ck-path-3"
            fill="none"
            stroke="#34d399"
            strokeWidth={activeArc === 3 ? 3.8 : 2}
            opacity={activeArc === 3 ? 1 : 0.28}
            className={activeArc === 3 ? 'ck-arc-flow' : undefined}
            markerEnd="url(#ck-m-g)"
          />
          <use
            href="#ck-path-4"
            fill="none"
            stroke="#c084fc"
            strokeWidth={activeArc === 4 ? 3.8 : 2}
            opacity={activeArc === 4 ? 1 : 0.3}
            className={activeArc === 4 ? 'ck-arc-flow' : undefined}
            markerEnd="url(#ck-m-p)"
          />

          {/* Glowing Animated Data Packets on Active Handoff Arc */}
          {!paused && activeArc === 1 && (
            <>
              <circle r="5.8" fill="#dbeafe">
                <animateMotion dur="1.6s" repeatCount="indefinite">
                  <mpath href="#ck-path-1" />
                </animateMotion>
              </circle>
              <circle r="3.8" fill="#60a5fa" opacity="0.8">
                <animateMotion dur="1.6s" begin="-0.8s" repeatCount="indefinite">
                  <mpath href="#ck-path-1" />
                </animateMotion>
              </circle>
            </>
          )}
          {!paused && activeArc === 2 && (
            <>
              <circle r="5.5" fill="#d1fae5">
                <animateMotion dur="1.6s" repeatCount="indefinite">
                  <mpath href="#ck-path-2" />
                </animateMotion>
              </circle>
              <circle r="3.6" fill="#34d399" opacity="0.8">
                <animateMotion dur="1.6s" begin="-0.8s" repeatCount="indefinite">
                  <mpath href="#ck-path-2" />
                </animateMotion>
              </circle>
            </>
          )}
          {!paused && activeArc === 3 && (
            <>
              <circle r="5.8" fill="#a7f3d0">
                <animateMotion dur="1.6s" repeatCount="indefinite">
                  <mpath href="#ck-path-3" />
                </animateMotion>
              </circle>
              <circle r="3.8" fill="#10b981" opacity="0.8">
                <animateMotion dur="1.6s" begin="-0.8s" repeatCount="indefinite">
                  <mpath href="#ck-path-3" />
                </animateMotion>
              </circle>
            </>
          )}
          {!paused && activeArc === 4 && (
            <>
              <circle r="5.8" fill="#f3e8ff">
                <animateMotion dur="1.6s" repeatCount="indefinite">
                  <mpath href="#ck-path-4" />
                </animateMotion>
              </circle>
              <circle r="3.8" fill="#a855f7" opacity="0.8">
                <animateMotion dur="1.6s" begin="-0.8s" repeatCount="indefinite">
                  <mpath href="#ck-path-4" />
                </animateMotion>
              </circle>
            </>
          )}

          {/* Flow Label Pills */}
          <g opacity={activeArc === 1 ? 1 : 0.6}>
            <rect x="294" y="18" width="232" height="23" rx="11.5" fill="#1e3a8a" stroke="#60a5fa" strokeWidth={activeArc === 1 ? 1.8 : 1} />
            <text x="410" y="33" textAnchor="middle" fill="#dbeafe" fontSize="9.8" fontWeight="750">
              ① Sealed Release (factory.release/1) →
            </text>
          </g>
          <g opacity={activeArc === 2 ? 1 : 0.6}>
            <rect x="312" y="63" width="196" height="21" rx="10.5" fill="#064e3b" stroke="#34d399" strokeWidth={activeArc === 2 ? 1.8 : 1} />
            <text x="410" y="77" textAnchor="middle" fill="#d1fae5" fontSize="9.6" fontWeight="750">
              ← ② Verdict ({compositePct !== null ? `RSI ${compositePct.toFixed(1)}%` : 'Awaiting Lab'})
            </text>
          </g>
          <g opacity={activeArc === 3 ? 1 : 0.6}>
            <rect x="570" y="208" width="198" height="23" rx="11.5" fill="#064e3b" stroke="#34d399" strokeWidth={activeArc === 3 ? 1.8 : 1} />
            <text x="669" y="223" textAnchor="middle" fill="#a7f3d0" fontSize="9.6" fontWeight="750">
              ③ RO Telemetry + Lab Diag
            </text>
          </g>
          <g opacity={activeArc === 4 ? 1 : 0.6}>
            <rect x="52" y="208" width="204" height="23" rx="11.5" fill="#3b0764" stroke="#c084fc" strokeWidth={activeArc === 4 ? 1.8 : 1} />
            <text x="154" y="223" textAnchor="middle" fill="#f3e8ff" fontSize="9.6" fontWeight="750">
              ④ Approved Fix → Next Round
            </text>
          </g>

          {/* Center Glowing Flywheel Core */}
          <g className="ck-pod-clickable" onClick={() => onNavigate('benchmark')}>
            <circle cx="410" cy="166" r="62" fill="#0f172a" stroke="url(#ck-ring-g)" strokeWidth="4.2" />
            <circle cx="410" cy="166" r="53" fill="rgba(30,41,59,0.75)" stroke="rgba(148,163,184,0.25)" strokeWidth="1" />
            <text x="410" y="144" textAnchor="middle" fill="#94a3b8" fontSize="8.4" fontWeight="750" letterSpacing="0.08em">
              E2E ROUND · STEP {s + 1}/8
            </text>
            <text x="410" y="167" textAnchor="middle" fill="#ffffff" fontSize="17" fontWeight="800" fontFamily="SF Mono,Menlo,monospace">
              {genLabel}
            </text>
            <text
              x="410"
              y="185"
              textAnchor="middle"
              fill={labBlockedNow ? '#f87171' : '#34d399'}
              fontSize="10"
              fontWeight="800"
              fontFamily="SF Mono,Menlo,monospace"
            >
              {compositePct !== null ? `RSI ${compositePct.toFixed(1)}%` : `${stepObj.short} Focus`}
            </text>
            <text x="410" y="199" textAnchor="middle" fill="#93c5fd" fontSize="8" fontWeight="700" fontFamily="SF Mono,Menlo,monospace">
              {headroomPct !== null ? `${ie1h.toFixed(1)} IE/h · ${headroomPct.toFixed(1)}% gap` : `${ie1h.toFixed(1)} IE/h · standby`}
            </text>
          </g>

          {/* POD 1: SOFTWARE FACTORY */}
          <g className={`ck-pod-clickable ${p === 0 ? 'ck-active-glow-l1' : ''}`} onClick={() => onNavigate('factory', campaign ? 'intent' : 'summary')}>
            <rect x="14" y="36" width="248" height="128" rx="14" fill="rgba(15,23,42,0.94)" stroke="#3b82f6" strokeWidth={p === 0 ? 3 : 1.8} />
            <rect x="14" y="36" width="248" height="27" rx="12" fill="#1d4ed8" />
            <text x="26" y="53" fill="#ffffff" fontSize="10.2" fontWeight="800">
              SOFTWARE FACTORY
            </text>
            <text x="250" y="53" textAnchor="end" fill="#bfdbfe" fontSize="8.8" fontWeight="800">
              {campaign ? '● LIVE' : p === 0 ? `${stepObj.short.toUpperCase()} ●` : completedStep >= 2 ? 'SEALED ✓' : 'LIVE'}
            </text>
            <text x="26" y="81" fontSize="10.8" fontWeight="750">
              <tspan fill={s === 0 ? '#60a5fa' : completedStep >= 0 ? '#34d399' : '#94a3b8'}>
                {s === 0 ? '▶ ' : ''}Intent
              </tspan>
              <tspan fill="#475569"> · </tspan>
              <tspan fill={s === 1 ? '#60a5fa' : completedStep >= 1 ? '#34d399' : '#94a3b8'}>
                {s === 1 ? '▶ ' : ''}Planner
              </tspan>
              <tspan fill="#475569"> · </tspan>
              <tspan fill={s === 2 ? '#60a5fa' : completedStep >= 2 ? '#34d399' : '#94a3b8'}>
                {s === 2 ? '▶ ' : ''}Scheduler
              </tspan>
            </text>
            <text x="26" y="102" fill="#93c5fd" fontSize="10">
              ● {snapshot?.kpi.factory.delivery_count ?? 0} deliveries · {snapshot?.kpi.factory.sealed_release_count ?? 0} sealed
            </text>
            {campaign ? (
              <a href={cockpitHref('factory', { sub: 'intent' })} onClick={(event) => {
                event.preventDefault();
                event.stopPropagation();
                onNavigate('factory', 'intent');
              }} data-testid="factory-runs-active-campaign">
                <rect x="22" y="109" width="232" height="45" fill="transparent" />
                <text x="26" y="122" fill="#bfdbfe" fontSize="10" fontWeight="800" className="ck-mono">
                  {campaign.campaign_id}
                </text>
                <text x="26" y="146" fill="#e2e8f0" fontSize="10" fontWeight="700">
                  Iter {campaign.current_iteration}/{campaign.iterations_k} · {campaign.phase ??
                    (campaign.status === 'stopping_after_current' ? 'Stopping after current' : 'Running')}
                </text>
              </a>
            ) : (
              <>
                <text x="26" y="122" fill="#cbd5e1" fontSize="9.8">
                  ● Plan: {formatHumanMachineId(planId, { kind: 'plan', fallback: 'None yet' })} · Active {snapshot?.kpi.factory.active_schedulers ?? 0}
                </text>
                <text x="26" y="146" fill="#94a3b8" fontSize="9.1" className="ck-mono">
                  {releaseDigest ? `sha256:${shortSha(releaseDigest, 16)}` : 'awaiting sealed release…'}
                </text>
              </>
            )}
          </g>

          {/* POD 2: LAB */}
          <g className={`ck-pod-clickable ${p === 1 ? 'ck-active-glow-l2' : ''}`} onClick={() => onNavigate('lab', 'split')}>
            <rect
              x="558"
              y="36"
              width="248"
              height="128"
              rx="14"
              fill="rgba(15,23,42,0.94)"
              stroke={labBlockedNow ? '#ef4444' : '#10b981'}
              strokeWidth={p === 1 ? 3 : 1.8}
            />
            <rect x="558" y="36" width="248" height="27" rx="12" fill={labBlockedNow ? '#b91c1c' : '#047857'} />
            <text x="570" y="53" fill="#ffffff" fontSize="10.2" fontWeight="800">
              LAB · HARDWARE TRUTH
            </text>
            <text x="794" y="53" textAnchor="end" fill="#a7f3d0" fontSize="8.8" fontWeight="800">
              {p === 1 ? `${stepObj.short.toUpperCase()} ●` : snapshot?.kpi.lab.status === 'live' ? 'LIVE' : 'STANDBY'}
            </text>
            <text x="572" y="81" fontSize="10.8" fontWeight="750">
              <tspan fill={s === 3 ? '#34d399' : completedStep >= 3 ? '#6ee7b7' : '#94a3b8'}>
                {s === 3 ? '▶ ' : ''}Lab Manager
              </tspan>
              <tspan fill="#475569"> · </tspan>
              <tspan fill={s === 4 ? (labBlockedNow ? '#f87171' : '#34d399') : completedStep >= 4 ? '#6ee7b7' : '#94a3b8'}>
                {s === 4 ? '▶ ' : ''}Lab Agent
              </tspan>
            </text>
            <text
              x="572"
              y="102"
              fill={labBlockedNow ? '#fca5a5' : '#6ee7b7'}
              fontSize="10"
              data-testid="factory-runs-lab-queue-summary"
            >
              ●{' '}
              {labBlockedNow
                ? 'Guard Blocked — Promotion Vetoed'
                : `Verified ${snapshot?.kpi.lab.reported_valid_count ?? 0} · ${labQueueSummary(snapshot).label}`}
            </text>
            <text x="572" y="122" fill="#cbd5e1" fontSize="9.8">
              ● Req: {labReqId || 'standby (:8790)'}
            </text>
            <text x="572" y="146" fill="#94a3b8" fontSize="9.1" fontFamily="SF Mono,Menlo,monospace">
              {reportSha ? `sha256:${shortSha(reportSha, 16)}` : 'report.json pending run…'}
            </text>
          </g>

          {/* POD 3: RSI */}
          <g className={`ck-pod-clickable ${p === 2 ? 'ck-active-glow-l3' : ''}`} onClick={() => onNavigate('rsi', 'deck')}>
            <rect x="256" y="244" width="308" height="82" rx="13" fill="rgba(15,23,42,0.96)" stroke="#a855f7" strokeWidth={p === 2 ? 3 : 1.8} />
            <text x="272" y="264" fill="#e9d5ff" fontSize="10.8" fontWeight="800">
              RSI · {rsiAutonomy} ({rsiMode.toUpperCase()})
            </text>
            <text
              x="548"
              y="264"
              textAnchor="end"
              fill={p === 2 ? '#e9d5ff' : pendingApprovals > 0 ? '#fbbf24' : '#34d399'}
              fontSize="9"
              fontWeight="800"
            >
              {p === 2 ? `${stepObj.short.toUpperCase()} ●` : pendingApprovals > 0 ? `${pendingApprovals} PENDING` : 'RO SYNC'}
            </text>
            <text x="272" y="284" fontSize="10.4" fontWeight="750">
              <tspan fill={s === 5 ? '#d8b4fe' : completedStep >= 5 ? '#34d399' : '#94a3b8'}>
                {s === 5 ? '▶ ' : ''}Observer
              </tspan>
              <tspan fill="#475569"> · </tspan>
              <tspan fill={s === 6 ? '#d8b4fe' : completedStep >= 6 ? '#34d399' : '#94a3b8'}>
                {s === 6 ? '▶ ' : ''}Orchestrator
              </tspan>
              <tspan fill="#475569"> · </tspan>
              <tspan fill={s === 7 ? '#d8b4fe' : '#94a3b8'}>
                {s === 7 ? '▶ ' : ''}Iterator
              </tspan>
            </text>
            <text x="272" y="302" fill="#cbd5e1" fontSize="9.6">
              ● Diagnoses: {snapshot?.kpi.rsi.diagnosis_count ?? 0} · Handoffs: {String(snapshot?.loops.rsi.summary?.handoff_count ?? 0)}
            </text>
            <text x="272" y="317" fill="#c4b5fd" fontSize="9" fontFamily="SF Mono,Menlo,monospace">
              {diagKey ? `${diagKey}: anchored to verified report.json` : 'network_mode: none · zero-trust RO boundary'}
            </text>
          </g>
        </svg>

        {/* Interactive 8-Step E2E Round Progress Rail */}
        <div className="ck-e2e-rail" data-testid="cockpit-e2e-rail">
          {E2E_STEPS.map((step) => {
            const isCur = step.idx === s;
            const isDone = step.idx <= completedStep && !isCur;
            const activeCls = step.loop === 0 ? 'active-l1' : step.loop === 1 ? 'active-l2' : 'active-l3';
            return (
              <button
                key={step.idx}
                type="button"
                className={`ck-e2e-step ${isCur ? activeCls : isDone ? 'done' : ''}`}
                onClick={() => onSelectStep(step.idx)}
                title={step.title}
                data-testid={`e2e-step-${step.idx}`}
              >
                <span className="st-num">{isCur ? '●' : isDone ? '✓' : `${step.idx + 1}/8`}</span>
                <span className="st-name">{step.short}</span>
              </button>
            );
          })}
        </div>
      </div>

      {/* Compact Live Benchmarking Callout Strip */}
      <div className="ck-bench-callout" data-testid="overview-benchmark-callout">
        <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
          <span className="ck-pill ck-pill-bench">Live Product Benchmark</span>
          <span style={{ fontSize: 11.5, color: '#0f172a' }}>
            {latestCard && latestCard.composite_pct !== null ? (
              <>
                <strong>
                  Latest Certified ({latestCard.generation_label}): RSI composite {latestCard.composite_pct.toFixed(1)}%
                </strong>{' '}
                · Decode {measuredDims?.decode.measured ? `${measuredDims.decode.pct}%` : 'N/A'} · TTFT{' '}
                {measuredDims?.ttft.measured ? `${measuredDims.ttft.pct}%` : 'N/A'} · Mem{' '}
                {measuredDims?.mem.measured ? `${measuredDims.mem.pct}%` : 'N/A'} · Quality{' '}
                {measuredDims?.quality.measured ? `${measuredDims.quality.pct}%` : 'N/A'} · P99{' '}
                {measuredDims?.p99.measured ? `${measuredDims.p99.pct}%` : 'N/A'}
              </>
            ) : (
              <>
                <strong>No Lab-verified benchmarks yet</strong> · First hardware scorecard lands when Loop 2 Lab reports a sealed run
              </>
            )}
          </span>
        </div>
        <button
          type="button"
          className="ck-btn ck-btn-l2"
          style={{ padding: '6px 12px', fontSize: 11 }}
          onClick={() => onNavigate('benchmark')}
        >
          Open Live Benchmarking Tab →
        </button>
      </div>
    </div>
  );
}
