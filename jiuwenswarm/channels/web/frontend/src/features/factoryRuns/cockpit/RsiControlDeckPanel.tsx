import { useMemo, useState } from 'react';
import { FileText, Settings, ShieldCheck } from 'lucide-react';
import {
  cockpitApi,
  type CockpitSlot,
  type CockpitSnapshot,
  type LiveBenchmarkPoint,
  type SlotInvokeResponse,
} from './cockpitApi';
import {
  RSI_CONTROL_NODES,
  buildOrchestrationReplyPayload,
  capabilityBadgeMeta,
  extractRsiDeckModel,
  shortSha,
  type CockpitArtifactKind,
  type CockpitLoopTab,
  type RsiConnectionLabel,
  type RsiProposalItem,
  type RsiSubTab,
} from './cockpitModel';
import { RsiEvidenceSummary } from './RsiEvidenceSummary';
import { RsiGovernanceModal } from './RsiGovernanceModal';

interface RsiControlDeckPanelProps {
  snapshot: CockpitSnapshot | null;
  connection: RsiConnectionLabel;
  refreshError: string | null;
  subTab: RsiSubTab;
  settingsOpen: boolean;
  onCloseSettings: () => void;
  onOpenSettings: () => void;
  onChangeSubTab: (sub: RsiSubTab) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
  onRefresh: () => Promise<void>;
  onNotify?: (message: string) => void;
}

const AUTONOMY_LADDER = [
  { lv: 0, label: 'A0 · Init & Verify' },
  { lv: 1, label: 'A1 · Observe & Diagnose' },
  { lv: 2, label: 'A2 · Private Iteration' },
  { lv: 3, label: 'A3 · Referee & CC Admit' },
  { lv: 4, label: 'A4 · Promote & Rollback' },
];

export function RsiControlDeckPanel({
  snapshot,
  connection,
  refreshError,
  subTab,
  settingsOpen,
  onCloseSettings,
  onOpenSettings,
  onChangeSubTab,
  onOpenArtifact,
  onNavigate,
  onRefresh,
  onNotify,
}: RsiControlDeckPanelProps) {
  const [selectedNodeId, setSelectedNodeId] = useState<string>('04');
  const [actionBusyKey, setActionBusyKey] = useState<string | null>(null);
  const [slotCheckResults, setSlotCheckResults] = useState<Record<string, SlotInvokeResponse>>({});
  const [runEvidenceId, setRunEvidenceId] = useState<string>('');
  const [runEvidenceText, setRunEvidenceText] = useState<string | null>(null);
  const [runEvidenceError, setRunEvidenceError] = useState<string | null>(null);
  const [runEvidenceLoading, setRunEvidenceLoading] = useState<boolean>(false);

  const current = connection === 'Synced';
  const model = useMemo(() => extractRsiDeckModel(snapshot, current), [snapshot, current]);
  const readable = model.status === 'live' || model.status === 'degraded_file_fallback';
  const selNode = useMemo(
    () => RSI_CONTROL_NODES.find((n) => n.id === selectedNodeId) ?? RSI_CONTROL_NODES[3],
    [selectedNodeId],
  );

  const handleProposalReply = async (proposal: RsiProposalItem, decision: 'approve' | 'reject') => {
    if (!proposal.canAct) {
      onNotify?.('Live operator approval requires a connected RSI daemon (:19207) and server-side operator token.');
      return;
    }
    setActionBusyKey(proposal.key);
    try {
      const payload = buildOrchestrationReplyPayload(proposal, decision, model.modeVersion);
      await cockpitApi.postRsiOrchestration(payload);
      await onRefresh();
      onNotify?.(`Proposal ${proposal.key} ${decision === 'approve' ? 'APPROVED' : 'REJECTED'} in immutable journal.`);
    } catch (err) {
      onNotify?.(`Orchestration reply failed: ${err instanceof Error ? err.message : String(err)}`);
    } finally {
      setActionBusyKey(null);
    }
  };

  const handleCheckSlot = async (slot: CockpitSlot) => {
    try {
      const res = await cockpitApi.invokeSlot(slot.id, {});
      setSlotCheckResults((prev) => ({ ...prev, [slot.id]: res }));
      onNotify?.(
        res.implemented
          ? `Slot ${slot.id} executed live.`
          : `Slot ${slot.id} contract verified (${res.status} · 501 descriptor).`,
      );
    } catch (err) {
      onNotify?.(`Slot invocation failed: ${err instanceof Error ? err.message : String(err)}`);
    }
  };

  const handleLoadRunEvidence = async (targetId: string) => {
    const clean = targetId.trim();
    if (!clean) return;
    setRunEvidenceLoading(true);
    setRunEvidenceError(null);
    try {
      const res = await cockpitApi.getRsiRunEvidence(clean);
      setRunEvidenceText(JSON.stringify(res.evidence, null, 2));
    } catch (err) {
      setRunEvidenceText(null);
      setRunEvidenceError(err instanceof Error ? err.message : String(err));
    } finally {
      setRunEvidenceLoading(false);
    }
  };

  // Top A0 -> A4 Autonomy Governance Ladder
  const ladder = (
    <div className="ck-card" style={{ padding: '10px 13px' }} data-testid="rsi-autonomy-ladder">
      <div className="ck-rsi-ladder">
        {AUTONOMY_LADDER.map((item) => {
          const isCur = item.lv === model.autonomyIndex;
          const isDone = item.lv < model.autonomyIndex;
          const isFuture = item.lv >= 2 && item.lv > model.autonomyIndex;
          return (
            <div
              key={item.lv}
              style={{
                padding: '7px 8px',
                borderRadius: 8,
                fontWeight: isCur ? 800 : 700,
                ...(isCur
                  ? {
                      background: '#7c3aed',
                      color: '#ffffff',
                      boxShadow: '0 3px 12px rgba(124,58,237,0.35)',
                    }
                  : isDone
                    ? {
                        background: '#ecfdf5',
                        border: '1px solid #6ee7b7',
                        color: '#065f46',
                      }
                    : isFuture
                      ? {
                          background: '#fffbeb',
                          border: '1.5px dashed #fcd34d',
                          color: '#b45309',
                        }
                      : {
                          background: '#f5f3ff',
                          border: '1px solid #c4b5fd',
                          color: '#5b21b6',
                        }),
              }}
            >
              {item.label}
              {isDone ? ' ✓' : isCur ? ' (ACTIVE)' : isFuture ? ' · NEXT' : ''}
            </div>
          );
        })}
      </div>
    </div>
  );

  // Bottom Zero-Trust Authority & Telemetry Footer
  const authorityBar = (
    <div className="ck-authority-bar" data-testid="rsi-authority-bar">
      <span>
        <b>Human</b> sets budget &amp; approval mode
      </span>
      <span>
        <b>Lab</b> returns independent hardware verdicts
      </span>
      <span>
        <b>Critic</b> can veto unsafe diffs
      </span>
      <span>
        <b>Referee</b> scores child vs reproduced parent
      </span>
      <span className="ck-mono" style={{ color: '#93c5fd' }}>
        Tokens Used: {model.tokensUsed !== null ? model.tokensUsed.toLocaleString() : '—'} · Model Calls:{' '}
        {model.modelCalls !== null ? model.modelCalls : '—'} · Active Agents: {model.activeWorkers}
      </span>
    </div>
  );

  // Interactive 9-Node RSI Control Ring SVG
  const ringSvg = (
    <svg viewBox="0 0 264 226" width="100%" style={{ maxHeight: 240 }} xmlns="http://www.w3.org/2000/svg" data-testid="rsi-control-ring">
      <circle cx="132" cy="113" r="74" fill="none" stroke="#ddd6fe" strokeWidth="2" />
      <circle cx="132" cy="113" r="38" fill="#4c1d95" />
      <text x="132" y="109" textAnchor="middle" fill="#ffffff" fontSize="9.5" fontWeight="800">
        Orchestrator
      </text>
      <text x="132" y="123" textAnchor="middle" fill="#d8b4fe" fontSize="8.2">
        {model.mode}
      </text>
      {RSI_CONTROL_NODES.map((n) => {
        const isSel = selectedNodeId === n.id;
        const isLiveNode = n.tier === 'a1_live' && current;
        const isFutureNode = n.tier === 'a2_a4_evolution' && model.autonomyIndex < 2;
        const suffix = isLiveNode ? (n.id === '04' ? ' ●' : ' ✓') : '';
        return (
          <g
            key={n.id}
            className="ck-rsi-node"
            onClick={() => setSelectedNodeId(n.id)}
            data-testid={`rsi-ring-node-${n.id}`}
          >
            <rect
              x={n.x}
              y={n.y}
              width={n.w}
              height="23"
              rx="11.5"
              fill={isSel ? '#7c3aed' : isLiveNode ? '#ecfdf5' : isFutureNode ? '#fffbeb' : '#f5f3ff'}
              stroke={isSel ? '#4c1d95' : isLiveNode ? '#059669' : isFutureNode ? '#f59e0b' : '#a78bfa'}
              strokeDasharray={isFutureNode && !isSel ? '4,2' : undefined}
              strokeWidth={isSel ? 2.2 : 1.4}
            />
            <text
              x={n.x + n.w / 2}
              y={n.y + 15}
              textAnchor="middle"
              fill={isSel ? '#ffffff' : isLiveNode ? '#065f46' : isFutureNode ? '#b45309' : '#5b21b6'}
              fontSize="8.6"
              fontWeight="750"
            >
              {n.shortLabel}
              {suffix}
            </text>
          </g>
        );
      })}
    </svg>
  );

  // Proposal / Approval Card
  const topProposal = model.pendingProposals[0] ?? null;
  const approvalCard = (
    <div
      style={{
        background: '#ffffff',
        border: '1px solid #ddd6fe',
        borderRadius: 10,
        padding: '12px 13px',
        display: 'flex',
        flexDirection: 'column',
        justifyContent: 'space-between',
        height: '100%',
      }}
      data-testid="rsi-approval-card"
    >
      <div>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 6, gap: 6 }}>
          <span className={`ck-pill ${topProposal ? 'ck-pill-amber' : 'ck-pill-l2'}`}>
            {topProposal ? 'Awaiting Operator Approval' : 'Queue Clear · Watching'}
          </span>
          <span className="ck-mono" style={{ fontSize: 10, color: '#6d28d9' }}>
            {topProposal ? topProposal.key : model.autonomyLevel}
          </span>
        </div>

        {topProposal ? (
          <>
            <div style={{ fontSize: 12.5, fontWeight: 800, color: '#0f172a', marginBottom: 5 }}>
              {topProposal.kind === 'fix' ? 'Proposed Fix Review' : 'Read-Only Diagnosis Approval'}
              {topProposal.runId ? (
                <>
                  {' '}
                  (<span className="ck-mono">{topProposal.runId}</span>)
                </>
              ) : null}
            </div>
            <div style={{ fontSize: 11.2, color: '#475569', lineHeight: 1.48, marginBottom: 8 }}>
              {topProposal.message}
            </div>
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                gap: 6,
                background: '#ede9fe',
                padding: '5px 8px',
                borderRadius: 6,
                marginBottom: 10,
              }}
            >
              <span className="ck-mono" style={{ fontSize: 9.5, color: '#6d28d9' }}>
                evidence: {topProposal.evidence[0] ? shortSha(topProposal.evidence[0], 14) : 'anchored'}
              </span>
              <button
                type="button"
                className="ck-src-btn ck-src-btn-l3"
                onClick={() => onOpenArtifact('rsi_diagnosis')}
              >
                <FileText size={10} aria-hidden />
                <span>diagnosis.json</span>
              </button>
            </div>
          </>
        ) : (
          <>
            <div style={{ fontSize: 12.5, fontWeight: 800, color: '#0f172a', marginBottom: 5 }}>
              {model.orchestrationState}
            </div>
            <div style={{ fontSize: 11.2, color: '#475569', lineHeight: 1.5, marginBottom: 10 }}>
              {model.diagnosisDisposition}
            </div>
          </>
        )}
      </div>

      {topProposal ? (
        <div style={{ display: 'flex', gap: 8 }}>
          <button
            type="button"
            className="ck-btn ck-btn-l2"
            style={{ flex: 1 }}
            disabled={actionBusyKey === topProposal.key || !topProposal.canAct}
            title={topProposal.canAct ? 'Approve via server-side operator proxy' : 'Requires live RSI + operator token'}
            onClick={() => void handleProposalReply(topProposal, 'approve')}
            data-testid="rsi-approve-btn"
          >
            {actionBusyKey === topProposal.key ? 'Submitting…' : '✓ Approve'}
          </button>
          <button
            type="button"
            className="ck-btn ck-btn-danger"
            style={{ flex: 0.65 }}
            disabled={actionBusyKey === topProposal.key || !topProposal.canAct}
            onClick={() => void handleProposalReply(topProposal, 'reject')}
            data-testid="rsi-reject-btn"
          >
            ✗ Reject
          </button>
        </div>
      ) : (
        <div style={{ display: 'flex', gap: 8 }}>
          <button
            type="button"
            className="ck-btn ck-btn-l3"
            style={{ flex: 1 }}
            onClick={onOpenSettings}
          >
            <Settings size={12} aria-hidden />
            <span>Governance &amp; Budget Settings</span>
          </button>
          <button
            type="button"
            className="ck-btn ck-btn-ghost"
            onClick={() => onNavigate('benchmark')}
          >
            Roofline →
          </button>
        </div>
      )}
    </div>
  );

  const renderSlotCard = (slot: CockpitSlot) => {
    const badge = capabilityBadgeMeta(slot.status);
    const invokeRes = slotCheckResults[slot.id];
    return (
      <div
        key={slot.id}
        className={`ck-card ${badge.isLive ? '' : 'is-dashed'}`}
        style={{
          borderTop: `3px solid ${badge.isLive ? '#7c3aed' : '#d97706'}`,
          display: 'flex',
          flexDirection: 'column',
          justifyContent: 'space-between',
        }}
        data-testid={`rsi-slot-card-${slot.id}`}
      >
        <div>
          <div className="ck-card-title">
            <span>{slot.title}</span>
            <span className={`ck-pill ${badge.pillClass}`}>{badge.label}</span>
          </div>
          <div style={{ fontSize: 11.5, color: '#475569', lineHeight: 1.48, marginBottom: 8 }}>
            {slot.description}
          </div>
          <div className="ck-kv-row">
            <span>Contract Schema</span>
            <span className="ck-mono" style={{ fontSize: 10.5 }}>{slot.contract_schema}</span>
          </div>
          <div className="ck-kv-row">
            <span>Direction</span>
            <span className="ck-mono" style={{ fontSize: 10.5 }}>{slot.direction}</span>
          </div>
          {slot.prerequisites.length > 0 && (
            <div style={{ marginTop: 8, fontSize: 10.5, color: '#64748b' }}>
              <strong>Prerequisites:</strong>
              <ul style={{ margin: '4px 0 0 16px', padding: 0 }}>
                {slot.prerequisites.slice(0, 3).map((p, i) => (
                  <li key={i}>{p}</li>
                ))}
              </ul>
            </div>
          )}
          {invokeRes && (
            <div
              className="ck-mono"
              style={{
                marginTop: 8,
                fontSize: 10,
                background: invokeRes.implemented ? '#ecfdf5' : '#fffbeb',
                border: `1px solid ${invokeRes.implemented ? '#a7f3d0' : '#fde68a'}`,
                borderRadius: 6,
                padding: '6px 8px',
                color: invokeRes.implemented ? '#065f46' : '#92400e',
              }}
            >
              {invokeRes.implemented ? '200 LIVE: ' : '501 CONTRACT: '}
              {invokeRes.message ?? invokeRes.status}
            </div>
          )}
        </div>
        <div style={{ display: 'flex', gap: 6, marginTop: 10 }}>
          <button
            type="button"
            className={`ck-btn ${badge.isLive ? 'ck-btn-l3' : 'ck-btn-ghost'}`}
            style={{ flex: 1 }}
            onClick={() => void handleCheckSlot(slot)}
          >
            <ShieldCheck size={12} aria-hidden />
            <span>{badge.isLive ? 'Invoke Live Handler' : 'Inspect 501 Contract'}</span>
          </button>
          <button
            type="button"
            className="ck-src-btn ck-src-btn-l3"
            style={{ padding: '6px 9px' }}
            onClick={() => onOpenArtifact('rsi_iterator')}
          >
            <FileText size={10} aria-hidden />
            <span>Spec</span>
          </button>
        </div>
      </div>
    );
  };

  const evidence = (
    <RsiEvidenceSummary
      rsi={snapshot?.loops.rsi}
      connection={connection}
      refreshError={refreshError}
      showRecords={subTab === 'deck'}
      onRefresh={onRefresh}
    />
  );
  if (!readable) return evidence;

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-rsi-control-deck">
      {(subTab === 'deck' || !current) && evidence}
      {ladder}

      {/* SUB-TAB 1: OBSERVER & FACTORY MAP */}
      {subTab === 'observer' && (
        <div className="ck-grid-2" data-testid="rsi-observer-view">
          <div className="ck-card" style={{ borderTop: '3px solid #7c3aed' }}>
            <div className="ck-card-title">
              <span>Observer &amp; Report Handoff Ledger</span>
              <span className="ck-pill ck-pill-l2">network_mode: none · RO</span>
            </div>
            <div className="ck-kv-row">
              <span>Polling Observers / Monitored Runs</span>
              <span className="ck-mono">
                {model.pollingObservers}/{model.totalObservers} polling · {model.monitoredRuns} runs
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Observed Report Handoffs</span>
              <span className="ck-mono">{model.handoffs.length} verified</span>
            </div>
            <div className="ck-kv-row">
              <span>Observer Local Triage Decision</span>
              <span style={{ color: '#6d28d9', fontWeight: 700 }}>{model.triageDecision}</span>
            </div>
            <div className="ck-kv-row">
              <span>Host Resource Budget</span>
              <span className="ck-mono">{model.hostResourceSummary}</span>
            </div>

            <div style={{ overflowX: 'auto', marginTop: 10 }}>
              <table className="ck-table">
                <thead>
                  <tr>
                    <th>Lab Request</th>
                    <th>Receipt SHA-256</th>
                    <th>Status</th>
                    <th>Output</th>
                  </tr>
                </thead>
                <tbody>
                  {model.handoffs.length === 0 ? (
                    <tr>
                      <td colSpan={4} style={{ textAlign: 'center', color: '#64748b', padding: 14 }}>
                        No verified report handoffs recorded yet.
                      </td>
                    </tr>
                  ) : (
                    model.handoffs.map((h, idx) => (
                      <tr key={`${h.requestId}-${idx}`}>
                        <td className="ck-mono">
                          <strong>{h.requestId}</strong>
                        </td>
                        <td className="ck-mono">{shortSha(h.receiptSha256 || h.reportSha256, 14)}</td>
                        <td>
                          <span className="ck-pill ck-pill-l3">{h.status}</span>
                        </td>
                        <td>
                          <button
                            type="button"
                            className="ck-src-btn ck-src-btn-l3"
                            onClick={() => onOpenArtifact('rsi_observer')}
                          >
                            <FileText size={10} aria-hidden />
                            <span>Receipt</span>
                          </button>
                        </td>
                      </tr>
                    ))
                  )}
                </tbody>
              </table>
            </div>
          </div>

          <div className="ck-card">
            <div className="ck-card-title">
              <span>Factory Map Coverage &amp; Readiness</span>
              <button
                type="button"
                className="ck-src-btn ck-src-btn-l3"
                onClick={() => onOpenArtifact('rsi_observer')}
              >
                <FileText size={10} aria-hidden />
                <span>observer.json</span>
              </button>
            </div>
            <div className="ck-kv-row">
              <span>Mapped Files / Findings / Gaps</span>
              <span className="ck-mono">
                {model.mapFilesCount ?? '—'} files · {model.mapFindings ?? '—'} findings · {model.mapGaps ?? 0} gaps
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Read-Only Mount Boundary</span>
              <span style={{ color: '#059669', fontWeight: 700 }}>
                Zero direct writes to Studio / Factory DBs ✓
              </span>
            </div>
            {model.mapReadiness.length > 0 && (
              <div style={{ marginTop: 10 }}>
                <div style={{ fontSize: 11, fontWeight: 750, color: '#334155', marginBottom: 6 }}>
                  Operation Readiness Checks
                </div>
                {model.mapReadiness.map((row, idx) => (
                  <div className="ck-kv-row" key={`${row.operation}-${idx}`}>
                    <span className="ck-mono">
                      {row.operation} ({row.level})
                    </span>
                    <span className={`ck-pill ${row.status === 'verified' ? 'ck-pill-l2' : 'ck-pill-amber'}`}>
                      {row.status}
                    </span>
                  </div>
                ))}
              </div>
            )}
            {model.mapSampleFiles.length > 0 && (
              <div
                style={{
                  marginTop: 10,
                  background: '#f8fafc',
                  border: '1px solid #e2e8f0',
                  borderRadius: 8,
                  padding: '9px 11px',
                  fontSize: 11,
                  color: '#475569',
                }}
              >
                <strong>Mapped Source Coverage:</strong>{' '}
                <span className="ck-mono">
                  {model.mapSampleFiles.map((f) => f.path).join(', ')}
                </span>
              </div>
            )}
          </div>
        </div>
      )}

      {/* SUB-TAB 2: ORCHESTRATOR & APPROVALS */}
      {subTab === 'orchestrator' && (
        <div className="ck-grid-2" data-testid="rsi-orchestrator-view">
          <div className="ck-card" style={{ borderTop: '3px solid #7c3aed', background: '#faf8ff' }}>
            <div className="ck-card-title">
              <span>Interactive 9-Node RSI Control Ring (Click Any Agent)</span>
              <span className="ck-pill ck-pill-l3">
                Selected: {selNode.id} {selNode.name}
              </span>
            </div>
            <div className="ck-rsi-ring-split">
              {ringSvg}
              <div className="ck-card" style={{ padding: 12 }}>
                <div style={{ fontSize: 12, fontWeight: 800, color: '#4c1d95', marginBottom: 4 }}>
                  Agent / {selNode.id} / {selNode.name}
                </div>
                <div className={`ck-pill ${selNode.tier === 'a1_live' ? 'ck-pill-l2' : 'ck-pill-amber'}`} style={{ marginBottom: 8 }}>
                  {selNode.tier === 'a1_live' ? 'A1 Active Control Plane' : 'A2–A4 Evolution Track'}
                </div>
                <div style={{ fontSize: 11, color: '#334155', marginBottom: 6 }}>
                  <strong>Role:</strong> {selNode.role}
                </div>
                <div style={{ fontSize: 11, color: '#475569', lineHeight: 1.45 }}>{selNode.defaultDetail}</div>
              </div>
            </div>
          </div>

          <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
            {approvalCard}

            {/* Live Orchestrator Activity Log + Run Evidence Lookup */}
            <div className="ck-card" style={{ padding: '11px 13px' }}>
              <div className="ck-card-title" style={{ marginBottom: 6 }}>
                <span>Live Orchestrator Activity Log</span>
                <span className="ck-pill ck-pill-muted ck-mono">{model.activityLogs.length} events</span>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 5, maxHeight: 150, overflow: 'auto' }}>
                {model.activityLogs.length === 0 ? (
                  <div style={{ fontSize: 11, color: '#64748b' }}>No recent RSI orchestration events recorded.</div>
                ) : (
                  model.activityLogs.map((l) => (
                    <div key={l.id} style={{ fontSize: 11, display: 'flex', gap: 8, alignItems: 'baseline' }}>
                      <span className="ck-mono" style={{ color: '#94a3b8', fontSize: 10, flexShrink: 0 }}>
                        {l.at ? l.at.slice(11, 19) : '—'}
                      </span>
                      <span className="ck-pill ck-pill-l3" style={{ padding: '1px 6px', fontSize: 9 }}>
                        {l.tag}
                      </span>
                      <span style={{ color: '#334155' }}>{l.message}</span>
                    </div>
                  ))
                )}
              </div>

              <div style={{ marginTop: 10, paddingTop: 8, borderTop: '1px solid #f1f5f9', display: 'flex', gap: 6 }}>
                <input
                  type="text"
                  placeholder="Inspect RSI run evidence (run_id)…"
                  value={runEvidenceId}
                  onChange={(e) => setRunEvidenceId(e.target.value)}
                  className="ck-mono"
                  style={{
                    flex: 1,
                    padding: '5px 8px',
                    fontSize: 11,
                    border: '1px solid #cbd5e1',
                    borderRadius: 7,
                  }}
                />
                <button
                  type="button"
                  className="ck-btn ck-btn-ghost"
                  style={{ padding: '5px 10px', fontSize: 11 }}
                  disabled={runEvidenceLoading || !runEvidenceId.trim()}
                  onClick={() => void handleLoadRunEvidence(runEvidenceId)}
                >
                  {runEvidenceLoading ? 'Loading…' : 'Fetch Evidence'}
                </button>
              </div>
              {runEvidenceError && (
                <div style={{ fontSize: 11, color: '#dc2626', marginTop: 6 }}>{runEvidenceError}</div>
              )}
              {runEvidenceText && (
                <pre className="ck-md-preview" style={{ marginTop: 8, maxHeight: 160 }}>
                  {runEvidenceText}
                </pre>
              )}
            </div>
          </div>
        </div>
      )}

      {/* SUB-TAB 3: ITERATOR (A2-A4 ENGINE & SLOTS) */}
      {subTab === 'iterator' && (
        <div className="ck-grid-3" data-testid="rsi-iterator-view">
          {model.iteratorSlots.length > 0 ? (
            model.iteratorSlots.map((slot) => renderSlotCard(slot))
          ) : (
            <div className="ck-card is-dashed" style={{ gridColumn: '1 / -1', textAlign: 'center', color: '#64748b' }}>
              No RSI iterator slots registered in snapshot.
            </div>
          )}
        </div>
      )}

      {/* DEFAULT SUB-TAB: 3-COMPONENT CONTROL DECK */}
      {subTab === 'deck' && (
        <div className="ck-rsi-deck-grid" data-testid="rsi-control-deck-split">
          {/* 1. Observer */}
          <div
            className="ck-card"
            style={{ borderTop: '3px solid #7c3aed', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
          >
            <div>
              <div className="ck-card-title">
                <span>1. Observer</span>
                <span className={`ck-pill ${current ? 'ck-pill-l2' : 'ck-pill-muted'}`}>Read-only · {connection}</span>
              </div>
              <div className="ck-kv-row">
                <span>Isolation</span>
                <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                  network=none
                </span>
              </div>
              <div className="ck-kv-row">
                <span>Recorded handoffs</span>
                <span className="ck-mono">{model.handoffs.length} receipts</span>
              </div>
              <div className="ck-kv-row">
                <span>Polling Observers</span>
                <span className="ck-mono">
                  {model.pollingObservers}/{model.totalObservers}
                </span>
              </div>
              <div className="ck-kv-row">
                <span>Factory Map</span>
                <span className="ck-mono">
                  {model.mapFilesCount !== null ? `${model.mapFilesCount} files` : 'pending'}
                </span>
              </div>
              <div style={{ marginTop: 8, display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  className="ck-src-btn ck-src-btn-l3"
                  style={{ flex: 1, justifyContent: 'center', padding: '5px 8px' }}
                  onClick={() => onOpenArtifact('rsi_observer')}
                >
                  <FileText size={10} aria-hidden />
                  <span>receipt.json</span>
                </button>
              </div>
            </div>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ marginTop: 10, width: '100%' }}
              onClick={() => onChangeSubTab('observer')}
            >
              Open Factory Map &amp; Handoffs →
            </button>
          </div>

          {/* 2. Orchestrator */}
          <div
            className="ck-card"
            style={{
              borderTop: '3px solid #7c3aed',
              background: '#faf8ff',
              borderColor: '#c4b5fd',
              display: 'flex',
              flexDirection: 'column',
              justifyContent: 'space-between',
            }}
          >
            <div className="ck-card-title">
              <span>2. Orchestrator (Click Any Node to Inspect)</span>
              <span className="ck-pill ck-pill-l3">
                Selected: {selNode.id} {selNode.name}
              </span>
            </div>
            <div className="ck-rsi-ring-split" style={{ flex: 1 }}>
              <div>
                {ringSvg}
                <div
                  style={{
                    fontSize: 10.5,
                    color: '#4c1d95',
                    background: '#ede9fe',
                    borderRadius: 7,
                    padding: '6px 8px',
                    marginTop: 4,
                  }}
                >
                  <strong>
                    {selNode.id} {selNode.name}:
                  </strong>{' '}
                  {selNode.role}
                </div>
              </div>
              {approvalCard}
            </div>
          </div>

          {/* 3. Iterator (A2-A4) */}
          <div
            className="ck-card"
            style={{ borderTop: '3px solid #7c3aed', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
          >
            <div>
              <div className="ck-card-title">
                <span>3. Iterator (A2–A4)</span>
                <span className="ck-pill ck-pill-amber">EVOLUTION</span>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 8, fontSize: 10.8 }}>
                {model.iteratorSlots.map((slot) => {
                  const badge = capabilityBadgeMeta(slot.status);
                  return (
                    <div
                      key={slot.id}
                      style={{
                        background: badge.isLive ? '#f5f3ff' : '#fffdf5',
                        border: badge.isLive ? '1px solid #c4b5fd' : '1.5px dashed #fcd34d',
                        borderRadius: 8,
                        padding: '8px 10px',
                        cursor: 'pointer',
                      }}
                      onClick={() => onChangeSubTab('iterator')}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
                        <strong style={{ color: badge.isLive ? '#5b21b6' : '#92400e' }}>{slot.title}</strong>
                        <span className={`ck-pill ${badge.pillClass}`} style={{ padding: '1px 6px', fontSize: 9 }}>
                          {badge.label}
                        </span>
                      </div>
                      <div style={{ color: '#475569', marginTop: 2 }}>{slot.description}</div>
                    </div>
                  );
                })}
              </div>
            </div>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ marginTop: 10, width: '100%' }}
              onClick={() => onChangeSubTab('iterator')}
            >
              Inspect A2–A4 Engine →
            </button>
          </div>
        </div>
      )}

      {authorityBar}

      <RsiGovernanceModal
        open={settingsOpen}
        model={model}
        onClose={onCloseSettings}
        onRefresh={onRefresh}
        onNotify={onNotify}
      />
    </div>
  );
}
