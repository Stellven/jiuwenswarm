import { FileText } from 'lucide-react';
import type { CockpitLineage, CockpitSnapshot, LiveBenchmarkPoint } from './cockpitApi';
import {
  shortSha,
  type CockpitArtifactKind,
  type CockpitLoopTab,
} from './cockpitModel';

interface LineageRelayDrawerProps {
  snapshot: CockpitSnapshot | null;
  selectedPoint: LiveBenchmarkPoint | null;
  selectedLineage: CockpitLineage | null;
  activeStep: number;
  completedStep: number;
  traceQuery: string;
  onOpenArtifact: (kind: CockpitArtifactKind) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
}

export function LineageRelayDrawer({
  snapshot,
  selectedPoint,
  selectedLineage,
  activeStep,
  completedStep,
  traceQuery,
  onOpenArtifact,
  onNavigate,
}: LineageRelayDrawerProps) {
  const s = activeStep;
  const q = traceQuery.trim().toLowerCase();
  const isMatch = (...vals: Array<string | null | undefined>) =>
    Boolean(q) && vals.some((v) => v && v.toLowerCase().includes(q));

  const genLabel = selectedPoint?.generation_label ?? selectedLineage?.lineage_id ?? 'Standby';
  const intentId = selectedPoint?.intent_run_id ?? selectedLineage?.intent_run_id ?? null;
  const planId = selectedPoint?.plan_id ?? selectedLineage?.plan_id ?? null;
  const releaseDigest = selectedPoint?.release_digest ?? selectedLineage?.deliveries?.[0]?.release_digest ?? null;
  const labReq = (selectedLineage?.lab_requests?.[0] as Record<string, unknown> | undefined) ?? null;
  const labReqId = selectedPoint?.lab_request_id ?? (labReq ? String(labReq.request_id ?? '') : null);
  const reportSha = selectedPoint?.report_sha256 ?? (labReq ? String(labReq.report_sha256 ?? '') : null);
  const handoff = (selectedLineage?.rsi_handoffs?.[0] as Record<string, unknown> | undefined) ?? null;
  const receiptSha = handoff ? String(handoff.receipt_sha256 ?? handoff.report_sha256 ?? '') : null;
  const diag = (selectedLineage?.diagnoses?.[0] as Record<string, unknown> | undefined) ?? null;
  const diagKey =
    selectedPoint?.rsi_driver?.diagnosis_key ??
    (diag ? String(diag.diagnosis_key ?? diag.key ?? diag.id ?? '') : null);

  const rowCls = (minStep: number, maxStep: number, loopIdx: 0 | 1 | 2, highlighted: boolean) => {
    if (highlighted) return 'highlighted';
    if (s >= minStep && s <= maxStep) {
      return loopIdx === 0 ? 'running-l1' : loopIdx === 1 ? 'running-l2' : 'running-l3';
    }
    if (completedStep < minStep && s < minStep) return 'pending-step';
    return '';
  };

  const blocked = Boolean(selectedPoint && selectedPoint.measured && !selectedPoint.guard_passed);
  const pendingApprovals = snapshot?.kpi.rsi.pending_approvals ?? 0;

  return (
    <div
      className="ck-card"
      style={{ display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
      data-testid="cockpit-lineage-drawer"
    >
      <div>
        <div className="ck-card-title">
          <span>Live E2E Relay &amp; SHA-256 Lineage</span>
          <span className="ck-pill ck-pill-muted ck-mono">
            {genLabel} · Step {s + 1}/8
          </span>
        </div>

        {/* Row 1: Intent & Planner */}
        <div
          className={`ck-lineage-item ${rowCls(0, 1, 0, isMatch(intentId, planId, selectedLineage?.task_id))}`}
          onClick={() => onNavigate('factory', s === 0 ? 'intent' : 'planner')}
        >
          <span className="ck-lin-badge" style={{ background: '#eff6ff', color: '#1d4ed8' }}>
            FACTORY
          </span>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
              <span>
                <strong>{intentId || planId ? 'Intent & Planner Verified' : 'Intent & Planner'}</strong>
                {planId || intentId ? (
                  <>
                    {' '}
                    · <span className="ck-mono">{planId ?? intentId}</span>
                  </>
                ) : null}
              </span>
              <button
                type="button"
                className="ck-src-btn"
                onClick={(e) => {
                  e.stopPropagation();
                  onOpenArtifact(s === 0 ? 'intent_contract' : 'plan_json');
                }}
              >
                <FileText size={10} aria-hidden />
                <span>{s === 0 ? 'contract.json' : 'plan.json'}</span>
              </button>
            </div>
            <div style={{ color: '#64748b' }}>
              {planId ? 'Contract frozen · TaskGraph compiled & checked' : 'Step 1–2 · Intent contract & formal TaskGraph'}
            </div>
          </div>
        </div>

        {/* Row 2: Scheduler Seal */}
        <div
          className={`ck-lineage-item ${rowCls(2, 2, 0, isMatch(releaseDigest, selectedPoint?.run_id))}`}
          onClick={() => onNavigate('factory', 'scheduler')}
        >
          <span className="ck-lin-badge" style={{ background: '#eff6ff', color: '#1d4ed8' }}>
            FACTORY
          </span>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
              <span>
                <strong>{releaseDigest ? 'Scheduler Sealed Release' : 'Scheduler Seal'}</strong>
                {releaseDigest ? (
                  <>
                    {' '}
                    · <span className="ck-mono">{shortSha(releaseDigest, 10)}</span>
                  </>
                ) : null}
              </span>
              {releaseDigest ? (
                <button
                  type="button"
                  className="ck-src-btn"
                  onClick={(e) => {
                    e.stopPropagation();
                    onOpenArtifact('release_manifest');
                  }}
                >
                  <FileText size={10} aria-hidden />
                  <span>release.json</span>
                </button>
              ) : (
                <span className="ck-pill ck-pill-muted" style={{ padding: '1px 6px', fontSize: 9 }}>
                  Step 3/8
                </span>
              )}
            </div>
            <div style={{ color: releaseDigest ? '#2563eb' : '#94a3b8', fontWeight: releaseDigest ? 650 : 500 }}>
              {releaseDigest ? 'Sealed factory.release/1 handed off to Lab Manager' : 'Pending sealed release digest…'}
            </div>
          </div>
        </div>

        {/* Row 3: Lab Manager Mailbox */}
        <div
          className={`ck-lineage-item ${rowCls(3, 3, 1, isMatch(labReqId))}`}
          onClick={() => onNavigate('lab', 'manager')}
        >
          <span className="ck-lin-badge" style={{ background: '#ecfdf5', color: '#047857' }}>
            LAB MGR
          </span>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
              <span>
                <strong>{labReqId ? 'Package Verified & Queued' : 'Lab Manager Verification'}</strong>
                {labReqId ? (
                  <>
                    {' '}
                    · <span className="ck-mono">{labReqId}</span>
                  </>
                ) : null}
              </span>
              {labReqId ? (
                <button
                  type="button"
                  className="ck-src-btn ck-src-btn-l2"
                  onClick={(e) => {
                    e.stopPropagation();
                    onOpenArtifact('lab_mailbox');
                  }}
                >
                  <FileText size={10} aria-hidden />
                  <span>mailbox.json</span>
                </button>
              ) : (
                <span className="ck-pill ck-pill-muted" style={{ padding: '1px 6px', fontSize: 9 }}>
                  Step 4/8
                </span>
              )}
            </div>
            <div style={{ color: '#64748b' }}>
              {labReqId ? 'Role-scoped Bearer auth · append-only mailbox verified' : 'Waiting for sealed release from Scheduler…'}
            </div>
          </div>
        </div>

        {/* Row 4: Lab Agent Hardware Verdict */}
        <div
          className={`ck-lineage-item ${rowCls(4, 4, 1, isMatch(reportSha))}`}
          onClick={() => onNavigate('lab', 'agent')}
        >
          <span className="ck-lin-badge" style={{ background: '#ecfdf5', color: '#047857' }}>
            LAB AGT
          </span>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
              <span>
                <strong>
                  {!reportSha
                    ? 'Spark Hardware Run'
                    : blocked
                      ? 'Hard Guard Blocked Build'
                      : 'Spark Certified Report'}
                </strong>
                {reportSha ? (
                  <>
                    {' '}
                    · <span className="ck-mono">{shortSha(reportSha, 10)}</span>
                  </>
                ) : null}
              </span>
              {reportSha ? (
                <button
                  type="button"
                  className="ck-src-btn ck-src-btn-l2"
                  onClick={(e) => {
                    e.stopPropagation();
                    onOpenArtifact('lab_report');
                  }}
                >
                  <FileText size={10} aria-hidden />
                  <span>report.json</span>
                </button>
              ) : (
                <span className="ck-pill ck-pill-muted" style={{ padding: '1px 6px', fontSize: 9 }}>
                  Step 5/8
                </span>
              )}
            </div>
            <div
              style={{
                color: !reportSha ? '#94a3b8' : blocked ? '#dc2626' : '#059669',
                fontWeight: reportSha ? 650 : 500,
              }}
            >
              {selectedPoint?.measured && selectedPoint.composite_pct !== null
                ? `${selectedPoint.composite_pct.toFixed(1)}% Roofline · ${selectedPoint.driver.label}`
                : 'Awaiting independent Spark hardware benchmark verdict…'}
            </div>
          </div>
        </div>

        {/* Row 5: RSI Observer RO Handoff */}
        <div
          className={`ck-lineage-item ${rowCls(5, 5, 2, isMatch(receiptSha))}`}
          onClick={() => onNavigate('rsi', 'observer')}
        >
          <span className="ck-lin-badge" style={{ background: '#f5f3ff', color: '#6d28d9' }}>
            RSI OBS
          </span>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
              <span>
                <strong>{receiptSha ? 'Observer Report Handoff' : 'Observer RO Report Sync'}</strong>
                {receiptSha ? (
                  <>
                    {' '}
                    · <span className="ck-mono">{shortSha(receiptSha, 10)}</span>
                  </>
                ) : null}
              </span>
              {receiptSha ? (
                <button
                  type="button"
                  className="ck-src-btn ck-src-btn-l3"
                  onClick={(e) => {
                    e.stopPropagation();
                    onOpenArtifact('rsi_observer');
                  }}
                >
                  <FileText size={10} aria-hidden />
                  <span>receipt.json</span>
                </button>
              ) : (
                <span className="ck-pill ck-pill-muted" style={{ padding: '1px 6px', fontSize: 9 }}>
                  Step 6/8
                </span>
              )}
            </div>
            <div style={{ color: '#64748b' }}>
              {receiptSha
                ? 'Air-gapped RO verified & reconciled (compareSealedArms)'
                : `RSI Observer (${snapshot?.kpi.rsi.status ?? 'offline'}) awaiting report receipt`}
            </div>
          </div>
        </div>

        {/* Row 6: RSI Orchestrator / Iterator */}
        <div
          className={`ck-lineage-item ${rowCls(6, 7, 2, isMatch(diagKey))}`}
          onClick={() => onNavigate('rsi', s === 7 ? 'iterator' : 'orchestrator')}
        >
          <span className="ck-lin-badge" style={{ background: '#f5f3ff', color: '#6d28d9' }}>
            {s === 7 ? 'RSI ITER' : 'RSI ORCH'}
          </span>
          <div style={{ flex: 1, minWidth: 0 }}>
            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
              <span>
                <strong>
                  {diagKey
                    ? `Diagnosis Linked (${diagKey})`
                    : s === 7
                      ? 'Iterator & A2–A4 Slots'
                      : 'Diagnosis & Next-Gen Iteration'}
                </strong>
              </span>
              <button
                type="button"
                className="ck-src-btn ck-src-btn-l3"
                onClick={(e) => {
                  e.stopPropagation();
                  onOpenArtifact(s === 7 ? 'rsi_iterator' : 'rsi_diagnosis');
                }}
              >
                <FileText size={10} aria-hidden />
                <span>{s === 7 ? 'slots.json' : 'diagnosis.json'}</span>
              </button>
            </div>
            <div style={{ color: diagKey ? '#6d28d9' : '#94a3b8', fontWeight: diagKey ? 650 : 500 }}>
              {diagKey
                ? selectedPoint?.rsi_driver?.summary ?? 'Grounded diagnosis linked to Lab report'
                : `Autonomy ${snapshot?.kpi.rsi.autonomy_level ?? 'A0'} · ${snapshot?.kpi.rsi.mode ?? 'Manual'} governance`}
            </div>
          </div>
        </div>
      </div>

      <div style={{ paddingTop: 10, borderTop: '1px solid #e2e8f0' }}>
        {pendingApprovals > 0 && (
          <div
            style={{
              background: '#f5f3ff',
              border: '1px solid #c4b5fd',
              borderRadius: 9,
              padding: '8px 10px',
              marginBottom: 8,
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              gap: 8,
            }}
          >
            <span style={{ fontSize: 11, color: '#4c1d95' }}>
              <strong>{pendingApprovals} RSI Proposal{pendingApprovals > 1 ? 's' : ''} Pending</strong> in Orchestrator
            </span>
            <button
              type="button"
              className="ck-btn ck-btn-l3"
              style={{ padding: '4px 10px', fontSize: 10.5 }}
              onClick={() => onNavigate('rsi', 'orchestrator')}
            >
              Review →
            </button>
          </div>
        )}
        <div style={{ display: 'flex', gap: 6 }}>
          <button type="button" className="ck-btn ck-btn-l1" style={{ flex: 1 }} onClick={() => onNavigate('factory', 'summary')}>
            Software Factory
          </button>
          <button type="button" className="ck-btn ck-btn-l2" style={{ flex: 1 }} onClick={() => onNavigate('lab', 'split')}>
            Lab
          </button>
          <button type="button" className="ck-btn ck-btn-l3" style={{ flex: 1 }} onClick={() => onNavigate('rsi', 'deck')}>
            RSI
          </button>
        </div>
      </div>
    </div>
  );
}
