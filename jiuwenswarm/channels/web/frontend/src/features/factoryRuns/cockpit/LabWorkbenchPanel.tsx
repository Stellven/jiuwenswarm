import { useMemo, useState } from 'react';
import { Download, Eye, FileText } from 'lucide-react';
import { type CockpitSnapshot, type LabDevice, type LabRequestSummary, type LiveBenchmarkPoint } from './cockpitApi';
import {
  capabilityBadgeMeta,
  extractArmComparisonRows,
  filterLabRequests,
  formatHumanLabRequestLabel,
  isLabRequestBlocked,
  labQueueSummary,
  shortSha,
  type CockpitArtifactKind,
  type CockpitLoopTab,
  type LabQueueFilter,
  type LabSubTab,
} from './cockpitModel';
import { CopyableIdBadge } from './CopyableIdBadge';
import { LabRequestDetailDrawer } from './LabRequestDetailDrawer';

interface LabWorkbenchPanelProps {
  snapshot: CockpitSnapshot | null;
  subTab: LabSubTab;
  selectedRequestId: string | null;
  onSelectRequest: (reqId: string) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
  onNotify?: (message: string) => void;
}

const deviceTone: Record<LabDevice['state'], string> = {
  idle: 'ck-pill-l2',
  busy: 'ck-pill-l1',
  stale: 'ck-pill-amber',
  offline: 'ck-pill-danger',
  unavailable: 'ck-pill-amber',
  disabled: 'ck-pill-muted',
};

function availableMemory(device: LabDevice) {
  const bytes = device.free_vram_bytes ?? device.available_unified_bytes;
  if (bytes == null) return 'Unknown';
  return `${(bytes / 2 ** 30).toFixed(1)} GiB ${device.free_vram_bytes === null ? 'shared' : 'VRAM'}`;
}

function DeviceQueue({ devices, shared }: { devices: LabDevice[]; shared?: number }) {
  return (
    <section className="ck-card" aria-label="Lab device queue" data-testid="factory-runs-lab-device-queue">
      <div className="ck-card-title">
        <span>Device queue</span>
        <span className="ck-pill ck-pill-muted" data-testid="factory-runs-lab-shared-pending">
          Shared pending · {shared ?? 'Unknown'}
        </span>
      </div>
      {devices.length ? (
        <div
          className="ck-lab-table-scroll ck-device-queue"
          role="region"
          aria-label="Device assignments"
          tabIndex={0}
          data-testid="factory-runs-lab-devices-scroll"
        >
          <table className="ck-table">
            <thead>
              <tr>
                <th>Target</th>
                <th>GPU UUID</th>
                <th>Health</th>
                <th>Available memory</th>
                <th>Queued</th>
                <th>Lease owner</th>
                <th>Last heartbeat (UTC)</th>
              </tr>
            </thead>
            <tbody>
              {devices.map((device) => (
                <tr key={device.target_id} data-testid={`factory-runs-lab-device-${device.target_id}`}>
                  <td>
                    <strong>{device.target_id}</strong>
                    {device.profile && <div>{device.profile}</div>}
                  </td>
                  <td className="ck-mono">{device.gpu_uuid ?? 'Unknown'}</td>
                  <td>
                    <span className={`ck-pill ${deviceTone[device.state]}`}>{device.state}</span>
                  </td>
                  <td>{availableMemory(device)}</td>
                  <td>{device.queue_depth}</td>
                  <td className="ck-mono">{device.lease_owner ?? (device.state === 'idle' ? 'None' : 'Unknown')}</td>
                  <td className="ck-mono">
                    {device.observed_at
                      ? new Date(device.observed_at).toISOString().slice(0, 19).replace('T', ' ')
                      : 'Unknown'}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        </div>
      ) : (
        <span>No devices registered.</span>
      )}
    </section>
  );
}

export function LabWorkbenchPanel({
  snapshot,
  subTab,
  selectedRequestId,
  onSelectRequest,
  onOpenArtifact,
  onNavigate,
  onNotify,
}: LabWorkbenchPanelProps) {
  const [queueFilter, setQueueFilter] = useState<LabQueueFilter>('all');
  const [drawerRequestId, setDrawerRequestId] = useState<string | null>(null);

  const labLoop = snapshot?.loops.lab;
  const requests = useMemo(() => labLoop?.requests ?? [], [labLoop?.requests]);
  const series = useMemo(() => snapshot?.live_benchmark.series ?? [], [snapshot?.live_benchmark.series]);

  const pointsByReqId = useMemo(() => {
    const map = new Map<string, LiveBenchmarkPoint>();
    for (const pt of series) {
      if (pt.lab_request_id) map.set(pt.lab_request_id, pt);
    }
    return map;
  }, [series]);

  const activeRequest: LabRequestSummary | null = useMemo(() => {
    if (requests.length === 0) return null;
    if (selectedRequestId) {
      const hit = requests.find((r) => r.request_id === selectedRequestId);
      if (hit) return hit;
    }
    return requests[0];
  }, [requests, selectedRequestId]);

  const activePoint = activeRequest ? pointsByReqId.get(activeRequest.request_id) ?? null : null;

  const filteredRequests = useMemo(
    () => filterLabRequests(requests, queueFilter, pointsByReqId),
    [pointsByReqId, queueFilter, requests],
  );

  const armRows = useMemo(
    () => extractArmComparisonRows(activeRequest, activePoint),
    [activePoint, activeRequest],
  );

  const labBadge = capabilityBadgeMeta(labLoop?.status ?? 'degraded_offline');
  const queue = labQueueSummary(snapshot);
  const activeRequests = filterLabRequests(requests, 'active', pointsByReqId);
  const activeLabel =
    !queue.available || activeRequests.some((r) => r.source === 'factory_sqlite') ? 'Open records' : 'Active';
  const devices = labLoop?.queue?.devices;
  const hardwareLabel = devices ? 'Lab Manager device routing' : snapshot?.live_benchmark.roofline.hardware_label;

  const totalMessages = requests.reduce((sum, r) => sum + (r.message_count ?? 0), 0);
  const totalOpenQuestions = requests.reduce((sum, r) => sum + (r.open_questions ?? 0), 0);
  const totalInvalid = requests.reduce((sum, r) => sum + (r.invalid_count ?? 0), 0);
  const blockedCount = requests.filter((r) => isLabRequestBlocked(r, pointsByReqId.get(r.request_id))).length;
  const totalDiags = requests.reduce((sum, r) => sum + (r.diagnosis_count ?? 0), 0);
  const latestDiagReq = requests.find((r) => (r.diagnosis_count ?? 0) > 0) ?? null;

  const gwCaps = labLoop?.gateway_capabilities;
  const targets = labLoop?.targets ?? [];
  const leases = devices?.filter((device) => device.lease_owner === activeRequest?.request_id);
  const lease = leases?.find((device) => device.target_id === activeRequest?.target_id)
    ?? (leases?.length === 1 ? leases[0] : null);
  const displayTargetId = activeRequest?.target_id ?? lease?.target_id ?? activeRequest?.accepted_by ?? null;
  const target = targets.find((item) => item.target_id === displayTargetId);
  const displayHardware =
    lease?.profile ?? activeRequest?.hardware ?? target?.hardware ?? activeRequest?.accepted_profile;
  const measIndex = labLoop?.measurement_index;

  const openCustodyDrawer = (reqId?: string | null) => {
    const target = reqId ?? activeRequest?.request_id ?? null;
    if (!target) {
      onNotify?.('No Lab request available yet to export custody bundle.');
      return;
    }
    onSelectRequest(target);
    setDrawerRequestId(target);
  };

  const banner = (
    <div className="ck-lab-banner" data-testid="lab-boundary-banner">
      <div style={{ display: 'flex', alignItems: 'center', gap: 12, minWidth: 0 }}>
        <div className="ck-lab-mark">LAB</div>
        <div style={{ minWidth: 0 }}>
          <div style={{ fontSize: 13.5, fontWeight: 800, color: '#065f46' }}>
            Independent Verification Boundary
            {hardwareLabel && (
              <span className="ck-mono" style={{ fontSize: 11.5 }}>
                {' '}
                · {hardwareLabel}
              </span>
            )}
          </div>
          <div style={{ fontSize: 11, color: '#047857', marginTop: 2 }}>
            3 Role-Scoped Bearer Tokens (<span className="ck-mono">factory / lab / rsi</span>) · 64 MiB Chunk Resume ·{' '}
            <strong className="ck-mono">swap_bytes=0 ENFORCED</strong> · Zero Self-Grading
          </div>
        </div>
      </div>
      <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
        {displayTargetId ? (
          <span className="ck-pill ck-pill-l2 ck-mono" data-testid="lab-target-pill">
            target: {displayTargetId}
            {displayHardware ? ` · hw: ${displayHardware}` : ''}
          </span>
        ) : (
          <span className="ck-pill ck-pill-amber ck-mono" data-testid="lab-target-pending-pill">
            {activeRequest ? 'Target unconfirmed' : 'No request selected'}
          </span>
        )}
        <span className={`ck-pill ${labBadge.pillClass}`}>
          {labLoop?.source ?? 'offline'} · {labBadge.label}
        </span>
        <span className="ck-pill ck-pill-muted ck-mono">Online devices · {snapshot?.kpi.lab.online_devices ?? 0}</span>
        <button
          type="button"
          className="ck-btn ck-btn-l2"
          onClick={() => openCustodyDrawer(activeRequest?.request_id)}
          data-testid="lab-banner-export-btn"
        >
          <Download size={12} aria-hidden />
          <span>Export Custody Bundle</span>
        </button>
      </div>
    </div>
  );

  const managerCol = (
    <div
      className="ck-card"
      style={{ borderTop: '3px solid #059669', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
      data-testid="lab-manager-column"
    >
      <div>
        <div className="ck-card-title">
          <span>Tier 2 · Lab Manager (Gateway, Queue, Index &amp; Custody)</span>
          <span className={`ck-pill ${labBadge.pillClass}`}>
            {labLoop?.source === 'lab_loop_gateway'
              ? 'HTTP :19220 LIVE'
              : labLoop?.source === 'lab_http'
                ? 'HTTP :8790 LIVE'
                : labBadge.label}
          </span>
        </div>

        <div className="ck-filter-bar" data-testid="lab-manager-filters">
          {(
            [
              ['all', `All (${requests.length})`],
              ['active', `${activeLabel} (${activeRequests.length})`],
              ['reported', `Reported (${requests.filter((r) => r.state === 'reported' && !isLabRequestBlocked(r, pointsByReqId.get(r.request_id))).length})`],
              ['blocked', `Blocked/Failed (${blockedCount})`],
            ] as const
          ).map(([id, label]) => (
            <button
              key={id}
              type="button"
              className={`ck-sub-btn ${queueFilter === id ? (id === 'blocked' ? 'on-danger' : 'on-l2') : ''}`}
              onClick={() => setQueueFilter(id)}
              data-testid={`lab-filter-${id}`}
            >
              {label}
            </button>
          ))}
        </div>

        <div
          className="ck-lab-table-scroll"
          role="region"
          aria-label="Lab Manager request history"
          tabIndex={0}
          data-testid="factory-runs-lab-request-queue-scroll"
        >
          <table className="ck-table">
            <thead>
              <tr>
                <th>Request ID</th>
                <th>Outcome</th>
                <th>Report Integrity</th>
                <th>Investigations &amp; Custody</th>
              </tr>
            </thead>
            <tbody>
              {filteredRequests.length === 0 ? (
                <tr>
                  <td colSpan={4} style={{ textAlign: 'center', color: '#64748b', padding: 18 }}>
                    No Lab Manager requests match the current filter.
                  </td>
                </tr>
              ) : (
                filteredRequests.map((item) => {
                  const pt = pointsByReqId.get(item.request_id) ?? null;
                  const blocked = isLabRequestBlocked(item, pt);
                  const isSel = activeRequest?.request_id === item.request_id;
                  const outcomeLabel =
                    item.outcome ??
                    (blocked && item.state === 'reported' ? 'failed' : item.state === 'reported' ? 'completed' : item.state);
                  const rptValid = item.report_valid ?? item.valid;
                  return (
                    <tr
                      key={item.request_id}
                      className={isSel ? (blocked ? 'blocked-row' : 'winner-row') : blocked ? 'blocked-row' : ''}
                      style={{ cursor: 'pointer' }}
                      onClick={() => onSelectRequest(item.request_id)}
                    >
                      <td>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                          <strong style={{ fontSize: 11.5, color: '#0f172a' }}>
                            {formatHumanLabRequestLabel(item, pt)}
                          </strong>
                          <CopyableIdBadge value={item.request_id} maxChars={16} stopPropagation />
                        </div>
                        {item.task_id && (
                          <div style={{ marginTop: 2 }}>
                            <CopyableIdBadge value={item.task_id} prefix="task" maxChars={18} stopPropagation />
                          </div>
                        )}
                      </td>
                      <td>
                        <span
                          className={`ck-pill ${
                            blocked || outcomeLabel === 'failed'
                              ? 'ck-pill-danger'
                              : item.state === 'reported'
                                ? 'ck-pill-l2'
                                : 'ck-pill-amber'
                          }`}
                        >
                          {outcomeLabel}
                        </span>
                      </td>
                      <td>
                        <span
                          style={{
                            color: item.manager_verified === false || rptValid === false ? '#dc2626' : '#047857',
                            fontWeight: 700,
                            fontSize: 11.5,
                          }}
                        >
                          {item.manager_verified === false
                            ? '✗ Invalid Envelope'
                            : rptValid === true
                              ? '✓ report_valid: true'
                              : rptValid === false
                                ? '✗ report_valid: false'
                                : item.manager_verified
                                  ? '✓ Envelope Bound (unverified)'
                                  : 'Staging'}
                        </span>
                        <br />
                        <span className="ck-mono" style={{ fontSize: 9.5, color: '#64748b' }}>
                          {item.checks_summary ? `${item.checks_summary} · ` : ''}
                          {shortSha(item.report_sha256 ?? item.release_digest, 14)}
                        </span>
                      </td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        <button
                          type="button"
                          className="ck-src-btn ck-src-btn-l2"
                          onClick={(e) => {
                            e.stopPropagation();
                            onSelectRequest(item.request_id);
                            setDrawerRequestId(item.request_id);
                          }}
                          data-testid={`lab-inspect-${item.request_id}`}
                        >
                          <Eye size={10} aria-hidden />
                          <span>Detail</span>
                        </button>
                        <button
                          type="button"
                          className="ck-src-btn ck-src-btn-l2"
                          style={{ marginLeft: 4 }}
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenArtifact('lab_mailbox', pt ?? undefined);
                          }}
                        >
                          <FileText size={10} aria-hidden />
                          <span>Queue</span>
                        </button>
                        <button
                          type="button"
                          className="ck-src-btn ck-src-btn-l2"
                          style={{ marginLeft: 4 }}
                          onClick={(e) => {
                            e.stopPropagation();
                            onOpenArtifact('lab_report', pt ?? undefined);
                          }}
                        >
                          <FileText size={10} aria-hidden />
                          <span>report.json</span>
                        </button>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      <div className="ck-grid-2" style={{ marginTop: 10, gap: 10 }}>
        <div
          style={{
            background: '#f8fafc',
            border: '1px solid #e2e8f0',
            borderRadius: 8,
            padding: '8px 10px',
            fontSize: 10.8,
            color: '#475569',
          }}
          data-testid="lab-gateway-seams"
        >
          <strong style={{ color: '#0f172a' }}>Gateway APIs (:19220 / :8790 Seam Status)</strong>
          <div className="ck-mono" style={{ fontSize: 9.8, marginTop: 3, lineHeight: 1.55 }}>
            {(
              [
                ['/v1/requests', gwCaps?.requests],
                ['/v1/queue', gwCaps?.queue],
                ['/v1/targets', gwCaps?.targets],
                ['/v1/measurements', gwCaps?.measurements],
                ['/v1/runs', gwCaps?.runs],
                ['/v1/retries', gwCaps?.retries],
              ] as const
            ).map(([ep, ok], idx) => (
              <span key={ep} style={{ color: ok ? '#047857' : '#94a3b8', marginRight: 7 }}>
                {idx > 0 ? '· ' : ''}
                {ok ? '✓' : '○'} {ep}
              </span>
            ))}
          </div>
          <div style={{ fontSize: 10, color: '#64748b', marginTop: 2 }}>
            Mailbox: {totalMessages} msgs · {totalOpenQuestions} open q · {totalInvalid} invalid
          </div>
        </div>

        <div
          style={{
            background: '#f5f3ff',
            border: '1px solid #ddd6fe',
            borderRadius: 8,
            padding: '8px 10px',
            fontSize: 10.8,
          }}
        >
          <strong style={{ color: '#4c1d95' }}>Measurement Index &amp; Investigation Dispatch</strong>
          <div style={{ color: '#6d28d9', marginTop: 2, lineHeight: 1.45 }}>
            {measIndex?.available
              ? `SQLite index LIVE (${measIndex.measured_row_count} measured rows; simulated/null excluded). `
              : 'SQLite /v1/measurements pending (:19220 unadvertised — reading direct report.json). '}
            Diagnoses: <span className="ck-mono">{totalDiags}</span>.
          </div>
        </div>
      </div>
    </div>
  );

  const agentCol = (
    <div
      className="ck-card"
      style={{ borderTop: '3px solid #059669', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
      data-testid="lab-agent-column"
    >
      <div>
        <div className="ck-card-title">
          <span>Tier 2 · Lab Agent (--preflight, Execution, Teardown &amp; Sealing)</span>
          <span className="ck-pill ck-pill-l2 ck-mono">
            {displayTargetId ?? 'No confirmed target'}
          </span>
        </div>

        <div
          className="ck-lab-table-scroll"
          role="region"
          aria-label="Lab Agent outcomes and custody"
          tabIndex={0}
          data-testid="factory-runs-lab-outcomes-scroll"
        >
          <table className="ck-table">
            <thead>
              <tr>
                <th>Generation / Target</th>
                <th>Preflight / Admit</th>
                <th>Roofline</th>
                <th>Peak Mem (cgroup)</th>
                <th>Outcome &amp; Custody</th>
              </tr>
            </thead>
            <tbody>
              {filteredRequests.length === 0 ? (
                <tr>
                  <td colSpan={5} style={{ textAlign: 'center', color: '#64748b', padding: 18 }}>
                    Awaiting Lab Agent claims and hardware verification runs.
                  </td>
                </tr>
              ) : (
                filteredRequests.map((item) => {
                  const pt = pointsByReqId.get(item.request_id) ?? null;
                  const blocked = isLabRequestBlocked(item, pt);
                  const isSel = activeRequest?.request_id === item.request_id;
                  const composite = pt?.measured ? pt.composite_pct : null;
                  const memDim = pt?.dimensions.mem;
                  const diagCount = item.diagnosis_count ?? 0;
                  const outcomeLabel =
                    item.outcome ?? (blocked && item.state === 'reported' ? 'failed' : item.state === 'reported' ? 'completed' : item.state);

                  return (
                    <tr
                      key={item.request_id}
                      className={blocked ? 'blocked-row' : isSel ? 'winner-row' : ''}
                      style={{ cursor: 'pointer' }}
                      onClick={() => onSelectRequest(item.request_id)}
                    >
                      <td>
                        <strong>{pt?.generation_label ?? shortSha(item.request_id, 12)}</strong>
                        <br />
                        <span className="ck-mono" style={{ fontSize: 9.5, color: '#64748b' }}>
                          {item.hardware ? `hw: ${item.hardware}` : item.target_id ?? item.accepted_by ?? 'target unadvertised'}
                        </span>
                      </td>
                      <td>
                        {item.admission_ok === true ? (
                          <span style={{ color: '#047857', fontWeight: 700 }}>✓ preflight · admit</span>
                        ) : item.admission_ok === false ? (
                          <span style={{ color: '#dc2626', fontWeight: 700 }}>✗ denied</span>
                        ) : (
                          <span style={{ color: '#64748b' }}>pending</span>
                        )}
                      </td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        {composite !== null ? (
                          <>
                            <span className="ck-bar-track">
                              <span
                                className="ck-bar-fill"
                                style={{
                                  width: `${composite}%`,
                                  background: blocked ? '#dc2626' : '#059669',
                                }}
                              />
                            </span>
                            <span className="ck-mono" style={{ fontWeight: 750 }}>
                              {composite.toFixed(1)}%
                            </span>
                          </>
                        ) : (
                          <span className="ck-mono" style={{ color: '#64748b' }}>—</span>
                        )}
                      </td>
                      <td
                        className="ck-mono"
                        style={{
                          color: memDim?.guard_failed ? '#dc2626' : memDim?.measured ? '#047857' : '#64748b',
                          fontWeight: memDim?.measured ? 700 : 500,
                        }}
                      >
                        {memDim?.measured ? memDim.raw_display : 'N/A'}
                      </td>
                      <td style={{ whiteSpace: 'nowrap' }}>
                        <span className={`ck-pill ${blocked || outcomeLabel === 'failed' ? 'ck-pill-danger' : item.state === 'reported' ? 'ck-pill-l2' : 'ck-pill-amber'}`}>
                          {outcomeLabel}
                        </span>
                        {diagCount > 0 && (
                          <button
                            type="button"
                            className="ck-src-btn ck-src-btn-l3"
                            style={{ marginLeft: 4 }}
                            onClick={(e) => {
                              e.stopPropagation();
                              onSelectRequest(item.request_id);
                              setDrawerRequestId(item.request_id);
                            }}
                            data-testid="factory-runs-lab-diagnosis"
                            data-variant={item.request_id}
                          >
                            {diagCount} diag
                          </button>
                        )}
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>

      <div className="ck-grid-2" style={{ marginTop: 10, gap: 10 }}>
        <div style={{ background: '#ecfdf5', border: '1px solid #a7f3d0', borderRadius: 8, padding: '9px 11px', fontSize: 11 }}>
          <strong style={{ color: '#065f46' }}>Agent Execution Boundary (cgroup v2 · memory_pool: null · swap=0)</strong>
          <div style={{ color: '#047857', marginTop: 2 }}>
            {blockedCount > 0
              ? `${blockedCount} build(s) failed hard guard: sealed evidence retains report_valid: true with outcome: failed.`
              : 'Owns --preflight, pack verification, cgroup v2 zero-swap execution, teardown & sealing report.json + measurement-record.json.'}
          </div>
        </div>
        <div
          style={{
            background: '#f5f3ff',
            border: '1px solid #ddd6fe',
            borderRadius: 8,
            padding: '9px 11px',
            fontSize: 11,
            cursor: totalDiags > 0 ? 'pointer' : 'default',
          }}
          onClick={() => {
            if (totalDiags > 0) onNavigate('rsi', 'orchestrator');
          }}
        >
          <strong style={{ color: '#4c1d95' }}>Active RSI Diagnosis Calls ({totalDiags})</strong>
          <div style={{ color: '#6d28d9', marginTop: 2 }}>
            {latestDiagReq?.latest_diagnosis_question
              ? latestDiagReq.latest_diagnosis_question
              : totalDiags > 0
                ? 'Lab Agent emitted request_diagnosis messages directly to Loop 3 RSI.'
                : 'No active Lab Agent request_diagnosis messages recorded yet.'}
          </div>
        </div>
      </div>
    </div>
  );

  const reportsView = (
    <div className="ck-card" data-testid="lab-verified-reports-view">
      <div className="ck-card-title" style={{ flexWrap: 'wrap' }}>
        <span>
          Verified Arm-by-Arm Lab Report (
          <span className="ck-mono">{activeRequest?.request_id ?? 'no request selected'}</span>
          {activePoint ? ` · ${activePoint.generation_label}` : ''})
        </span>
        <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
          <span
            className={`ck-pill ${
              (activeRequest?.report_valid ?? activeRequest?.valid) === false ? 'ck-pill-danger' : 'ck-pill-l2'
            }`}
          >
            report_valid:{' '}
            {(activeRequest?.report_valid ?? activeRequest?.valid) === null ||
            (activeRequest?.report_valid ?? activeRequest?.valid) === undefined
              ? 'unverified'
              : String(activeRequest?.report_valid ?? activeRequest?.valid)}
          </span>
          <span
            className={`ck-pill ${
              activeRequest && isLabRequestBlocked(activeRequest, activePoint) ? 'ck-pill-danger' : 'ck-pill-l2'
            }`}
          >
            outcome:{' '}
            {activeRequest?.outcome ??
              (activeRequest && isLabRequestBlocked(activeRequest, activePoint)
                ? 'failed'
                : activeRequest?.state === 'reported'
                  ? 'completed'
                  : activeRequest?.state ?? 'standby')}
          </span>
          <button
            type="button"
            className="ck-src-btn ck-src-btn-l2"
            style={{ padding: '4px 9px' }}
            onClick={() => openCustodyDrawer(activeRequest?.request_id)}
          >
            <Eye size={11} aria-hidden />
            <span>Thread &amp; report.md</span>
          </button>
          <button
            type="button"
            className="ck-src-btn ck-src-btn-l2"
            style={{ padding: '4px 9px' }}
            onClick={() => onOpenArtifact('lab_report', activePoint ?? undefined)}
          >
            <FileText size={11} aria-hidden />
            <span>report.json</span>
          </button>
        </div>
      </div>

      {requests.length > 1 && (
        <div className="ck-filter-bar">
          <span className="ck-sub-label">Select Request:</span>
          {requests.slice(0, 8).map((r) => (
            <button
              key={r.request_id}
              type="button"
              className={`ck-sub-btn ck-mono ${activeRequest?.request_id === r.request_id ? 'on-l2' : ''}`}
              onClick={() => onSelectRequest(r.request_id)}
            >
              {r.request_id}
            </button>
          ))}
        </div>
      )}

      <div style={{ overflowX: 'auto' }}>
        <table className="ck-table">
          <thead>
            <tr>
              <th>Metric (unified_metric · timing_source)</th>
              <th>Boundary</th>
              <th>Reference Arm</th>
              <th>Candidate Arm</th>
              <th>Roofline %</th>
              <th>Check Verdict</th>
            </tr>
          </thead>
          <tbody>
            {armRows.map((row) => (
              <tr key={row.key} className={row.guardFailed ? 'blocked-row' : ''}>
                <td>
                  <strong>{row.metricName}</strong>{' '}
                  <small style={{ color: '#64748b' }}>({row.directionHint})</small>
                </td>
                <td>{row.condition}</td>
                <td className="ck-mono">{row.referenceDisplay}</td>
                <td
                  className="ck-mono"
                  style={{
                    fontWeight: row.measured ? 750 : 500,
                    color: row.guardFailed ? '#dc2626' : row.measured ? '#047857' : '#64748b',
                  }}
                >
                  {row.candidateDisplay}
                </td>
                <td className="ck-mono">{row.rooflinePct !== null ? `${row.rooflinePct.toFixed(1)}%` : '—'}</td>
                <td>
                  <span
                    className={`ck-pill ${
                      row.verdictTone === 'fail'
                        ? 'ck-pill-danger'
                        : row.verdictTone === 'warn'
                          ? 'ck-pill-amber'
                          : row.verdictTone === 'pass'
                            ? 'ck-pill-l2'
                            : 'ck-pill-muted'
                    }`}
                  >
                    {row.verdictLabel}
                  </span>
                </td>
              </tr>
            ))}
          </tbody>
        </table>
      </div>
    </div>
  );

  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-lab-workbench">
      {banner}

      {labLoop?.degraded_reason && (
        <div className="ck-banner-notice" data-testid="lab-degraded-banner">
          <span>
            <strong>Lab Bridge Status ({labLoop.status}):</strong> {labLoop.degraded_reason}
          </span>
        </div>
      )}

      {subTab !== 'reports' && !queue.available && (
        <div className="ck-banner-notice" data-testid="factory-runs-lab-queue-unavailable">
          Live queue unavailable.{requests.length > 0 && ' Requests show their last recorded status.'}
        </div>
      )}
      {devices && subTab !== 'reports' && <DeviceQueue devices={devices} shared={labLoop?.queue?.shared_pending} />}
      {subTab === 'reports' && reportsView}
      {subTab === 'manager' && managerCol}
      {subTab === 'agent' && agentCol}
      {subTab === 'split' && <div className="ck-lab-split">{managerCol}{agentCol}</div>}

      <LabRequestDetailDrawer
        requestId={drawerRequestId}
        summary={drawerRequestId ? requests.find((r) => r.request_id === drawerRequestId) ?? null : null}
        point={drawerRequestId ? pointsByReqId.get(drawerRequestId) ?? null : null}
        onClose={() => setDrawerRequestId(null)}
        onNotify={onNotify}
        onOpenArtifact={onOpenArtifact}
        onNavigate={onNavigate}
      />
    </div>
  );
}
