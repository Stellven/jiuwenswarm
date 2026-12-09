import { useEffect, useState } from 'react';
import { Download, FileText, ShieldCheck, X } from 'lucide-react';
import {
  cockpitApi,
  type CustodyExportResult,
  type LabRequestDetail,
  type LabRequestSummary,
  type LiveBenchmarkPoint,
} from './cockpitApi';
import {
  capabilityBadgeMeta,
  shortSha,
  type CockpitArtifactKind,
  type CockpitLoopTab,
} from './cockpitModel';

interface LabRequestDetailDrawerProps {
  requestId: string | null;
  summary: LabRequestSummary | null;
  point: LiveBenchmarkPoint | null;
  onClose: () => void;
  onNotify?: (message: string) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
}

function summarizeMessageBody(body: Record<string, unknown> | null | undefined): string {
  if (!body || typeof body !== 'object') return '—';
  const note = body.note ?? body.question ?? body.reason ?? body.error;
  if (typeof note === 'string' && note.trim()) return note.trim();
  const lab = body.lab as Record<string, unknown> | undefined;
  if (lab && typeof lab.name === 'string') {
    return `Accepted by ${lab.name}${lab.profile ? ` (${String(lab.profile)})` : ''}`;
  }
  if (body.verdict || body.outcome) {
    return `Verdict: ${String(body.verdict ?? body.outcome)}`;
  }
  const keys = Object.keys(body);
  return keys.length > 0 ? keys.slice(0, 4).join(', ') : 'envelope posted';
}

export function LabRequestDetailDrawer({
  requestId,
  summary,
  point,
  onClose,
  onNotify,
  onOpenArtifact,
  onNavigate,
}: LabRequestDetailDrawerProps) {
  const [detail, setDetail] = useState<LabRequestDetail | null>(null);
  const [loading, setLoading] = useState<boolean>(false);
  const [error, setError] = useState<string | null>(null);
  const [exporting, setExporting] = useState<boolean>(false);
  const [custodyResult, setCustodyResult] = useState<CustodyExportResult | null>(null);
  const [custodyError, setCustodyError] = useState<string | null>(null);

  useEffect(() => {
    if (!requestId) {
      setDetail(null);
      setError(null);
      setCustodyResult(null);
      setCustodyError(null);
      return;
    }
    const controller = new AbortController();
    setLoading(true);
    setError(null);
    setCustodyResult(null);
    setCustodyError(null);
    void cockpitApi
      .getLabRequestDetail(requestId, controller.signal)
      .then((res) => {
        setDetail(res);
      })
      .catch((err: unknown) => {
        if (controller.signal.aborted) return;
        setError(err instanceof Error ? err.message : String(err));
      })
      .finally(() => {
        if (!controller.signal.aborted) setLoading(false);
      });

    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => {
      controller.abort();
      window.removeEventListener('keydown', onKeyDown);
    };
  }, [requestId, onClose]);

  if (!requestId) return null;

  const active = detail ?? summary;
  const capBadge = capabilityBadgeMeta(detail?.status ?? 'degraded_file_fallback');
  const messages = detail?.messages ?? [];
  const diagnoses = detail?.diagnoses ?? [];

  const handleExportCustody = async () => {
    setExporting(true);
    setCustodyError(null);
    try {
      const res = await cockpitApi.exportLabCustody(requestId);
      setCustodyResult(res);
      onNotify?.(`Exported offline custody bundle ${res.export_id} (${res.files.length} files)`);
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setCustodyError(msg);
      onNotify?.(`Custody export unavailable: ${msg}`);
    } finally {
      setExporting(false);
    }
  };

  return (
    <div
      className="ck-drawer-backdrop"
      data-testid="lab-request-detail-drawer"
      role="dialog"
      aria-modal="true"
      aria-label={`Lab Request ${requestId}`}
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="ck-drawer-panel">
        <div className="ck-drawer-head">
          <div style={{ minWidth: 0 }}>
            <div style={{ fontSize: 10.5, fontWeight: 800, color: '#059669', letterSpacing: '0.08em', textTransform: 'uppercase' }}>
              LOOP 2 · LAB REQUEST THREAD &amp; CUSTODY EVIDENCE
            </div>
            <h2 className="ck-mono" style={{ fontSize: 16, marginTop: 2, marginBottom: 4, wordBreak: 'break-all' }}>
              {requestId}
            </h2>
            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
              <span className={`ck-pill ${active?.valid === false ? 'ck-pill-danger' : 'ck-pill-l2'}`}>
                state: {active?.state ?? 'unknown'}
              </span>
              <span className={`ck-pill ${capBadge.pillClass}`}>{active?.source ?? capBadge.label}</span>
              {active?.accepted_by && (
                <span className="ck-pill ck-pill-muted ck-mono">agent: {active.accepted_by}</span>
              )}
              {active?.admission_ok === true && <span className="ck-pill ck-pill-l2">✓ admission</span>}
              {active?.admission_ok === false && <span className="ck-pill ck-pill-danger">✗ admission failed</span>}
              {active?.manager_verified === true && <span className="ck-pill ck-pill-l1">✓ manager verified</span>}
              {active?.manager_verified === false && <span className="ck-pill ck-pill-danger">✗ invalid msg</span>}
            </div>
          </div>
          <button
            type="button"
            className="ck-btn ck-btn-ghost"
            onClick={onClose}
            data-testid="lab-drawer-close"
          >
            <X size={13} aria-hidden />
            <span>Close</span>
          </button>
        </div>

        <div className="ck-drawer-body">
          {loading && (
            <div className="ck-card" style={{ textAlign: 'center', color: '#64748b', padding: 18 }}>
              Loading Lab request thread, admission receipt, and sanitized report…
            </div>
          )}

          {error && (
            <div className="ck-banner-notice" role="alert">
              <span>Live detail fetch notice: {error} (showing snapshot summary fields)</span>
            </div>
          )}

          {/* Package & Admission Verification */}
          <div className="ck-card" style={{ borderTop: '3px solid #059669' }}>
            <div className="ck-card-title">
              <span>Package Sealing &amp; Hardware Admission</span>
              <div style={{ display: 'flex', gap: 6 }}>
                <button
                  type="button"
                  className="ck-src-btn ck-src-btn-l2"
                  onClick={() => onOpenArtifact('lab_mailbox', point ?? undefined)}
                >
                  <FileText size={10} aria-hidden />
                  <span>mailbox.json</span>
                </button>
                <button
                  type="button"
                  className="ck-src-btn ck-src-btn-l2"
                  onClick={() => onOpenArtifact('lab_report', point ?? undefined)}
                >
                  <FileText size={10} aria-hidden />
                  <span>report.json</span>
                </button>
              </div>
            </div>
            <div className="ck-kv-row">
              <span>Package ID</span>
              <span className="ck-mono">{detail?.package?.package_id ?? active?.package_id ?? '—'}</span>
            </div>
            <div className="ck-kv-row">
              <span>Release Digest</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>
                {shortSha(detail?.package?.release_digest ?? active?.release_digest, 22)}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Report SHA-256</span>
              <span className="ck-mono" style={{ color: '#047857' }}>
                {shortSha(active?.report_sha256, 22)}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Origin Task / Run</span>
              <span className="ck-mono">
                {active?.task_id ?? '—'} · {active?.run_id ?? '—'}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Hardware Profile / Agent</span>
              <span className="ck-mono">
                {active?.accepted_profile ?? 'hw/dgx-spark'} · {active?.accepted_by ?? 'unclaimed'}
              </span>
            </div>
          </div>

          {/* Offline Custody Export Card */}
          <div className="ck-card" style={{ background: '#f0fdf4', borderColor: '#bbf7d0' }} data-testid="lab-custody-export-card">
            <div className="ck-card-title">
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, color: '#065f46' }}>
                <ShieldCheck size={14} aria-hidden />
                <span>Offline Custody Verification Bundle (.tar.gz)</span>
              </span>
              <button
                type="button"
                className="ck-btn ck-btn-l2"
                disabled={exporting}
                onClick={() => void handleExportCustody()}
                data-testid="lab-drawer-export-custody-btn"
              >
                <Download size={12} aria-hidden />
                <span>{exporting ? 'Exporting…' : 'Export Custody Bundle'}</span>
              </button>
            </div>
            <div style={{ fontSize: 11.5, color: '#047857', lineHeight: 1.45 }}>
              Runs server-side <code>lab_report_custody.export_received_report()</code> with Origin check and produces a
              tamper-evident <code>.tar.gz</code> archive verified independently of Studio.
            </div>
            {custodyError && (
              <div className="ck-banner-notice" style={{ marginTop: 8 }}>
                <span>{custodyError}</span>
              </div>
            )}
            {custodyResult && (
              <div
                style={{
                  marginTop: 10,
                  background: '#ffffff',
                  border: '1px solid #86efac',
                  borderRadius: 9,
                  padding: '10px 12px',
                }}
                data-testid="lab-custody-export-result"
              >
                <div className="ck-kv-row">
                  <span>Export ID</span>
                  <span className="ck-mono" style={{ fontWeight: 700 }}>{custodyResult.export_id}</span>
                </div>
                <div className="ck-kv-row">
                  <span>Archive SHA-256</span>
                  <span className="ck-mono">{shortSha(custodyResult.archive_sha256, 22)}</span>
                </div>
                <div className="ck-kv-row">
                  <span>Bundle Size / Files</span>
                  <span className="ck-mono">
                    {(custodyResult.archive_bytes / 1024).toFixed(1)} KiB · {custodyResult.files.length} files
                  </span>
                </div>
                <div style={{ marginTop: 8, display: 'flex', justifyContent: 'flex-end' }}>
                  <a
                    href={cockpitApi.custodyDownloadUrl(custodyResult.download_url)}
                    download={`${custodyResult.export_id}.tar.gz`}
                    className="ck-btn ck-btn-l2"
                    style={{ textDecoration: 'none' }}
                  >
                    <Download size={12} aria-hidden />
                    <span>Download {custodyResult.export_id}.tar.gz</span>
                  </a>
                </div>
              </div>
            )}
          </div>

          {/* Manager <-> Agent Message Thread Timeline */}
          <div className="ck-card" data-testid="lab-thread-timeline">
            <div className="ck-card-title">
              <span>Manager ↔ Agent Append-Only Message Timeline</span>
              <span className="ck-pill ck-pill-muted ck-mono">
                {messages.length} msg · {detail?.invalid_messages?.length ?? active?.invalid_count ?? 0} invalid
              </span>
            </div>
            {messages.length === 0 ? (
              <div style={{ fontSize: 11.5, color: '#64748b', padding: '8px 0' }}>
                No mailbox messages loaded for this request yet.
              </div>
            ) : (
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {messages.map((msg, idx) => {
                  const isLab = msg.sender === 'lab';
                  const isDiag = msg.type === 'request_diagnosis';
                  return (
                    <div className="ck-timeline-item" key={msg.id ?? idx}>
                      <span
                        className="ck-lin-badge"
                        style={{
                          background: isDiag ? '#f5f3ff' : isLab ? '#ecfdf5' : '#eff6ff',
                          color: isDiag ? '#6d28d9' : isLab ? '#047857' : '#1d4ed8',
                        }}
                      >
                        {isDiag ? 'RSI DIAG' : isLab ? 'LAB AGT' : 'FACTORY'}
                      </span>
                      <div style={{ flex: 1, minWidth: 0 }}>
                        <div style={{ display: 'flex', justifyContent: 'space-between', gap: 8 }}>
                          <span>
                            <strong>{msg.type ?? 'message'}</strong>{' '}
                            <span className="ck-mono" style={{ fontSize: 10, color: '#64748b' }}>
                              {msg.id ?? `#${idx + 1}`}
                            </span>
                          </span>
                          <span className="ck-mono" style={{ fontSize: 10, color: '#94a3b8' }}>
                            {String(msg.at ?? msg.timestamp ?? msg.created ?? '')}
                          </span>
                        </div>
                        <div style={{ color: '#475569', marginTop: 2 }}>
                          {summarizeMessageBody(msg.body)}
                        </div>
                      </div>
                    </div>
                  );
                })}
              </div>
            )}
          </div>

          {/* RSI Diagnosis Requests */}
          {diagnoses.length > 0 && (
            <div className="ck-card" style={{ borderTop: '3px solid #7c3aed' }}>
              <div className="ck-card-title">
                <span>Lab → RSI Diagnosis Calls ({diagnoses.length})</span>
                <button
                  type="button"
                  className="ck-btn ck-btn-l3"
                  style={{ padding: '4px 10px', fontSize: 11 }}
                  onClick={() => {
                    onClose();
                    onNavigate('rsi', 'orchestrator');
                  }}
                >
                  Open in Loop 3 RSI →
                </button>
              </div>
              <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                {diagnoses.map((dg, idx) => {
                  const body = (dg.body && typeof dg.body === 'object' ? dg.body : dg) as Record<string, unknown>;
                  return (
                    <div
                      key={String(dg.message_id ?? dg.id ?? idx)}
                      style={{ background: '#f5f3ff', border: '1px solid #ddd6fe', borderRadius: 8, padding: '8px 10px', fontSize: 11.5 }}
                    >
                      <div style={{ display: 'flex', justifyContent: 'space-between', gap: 6 }}>
                        <strong className="ck-mono" style={{ color: '#5b21b6' }}>
                          {String(dg.message_id ?? dg.id ?? `diag-${idx + 1}`)}
                        </strong>
                        <span className="ck-mono" style={{ fontSize: 10, color: '#6d28d9' }}>
                          {shortSha(String(body.report_sha256 ?? ''), 14)}
                        </span>
                      </div>
                      <div style={{ color: '#334155', marginTop: 3 }}>
                        {String(body.question ?? 'Diagnosis requested by Lab Agent')}
                      </div>
                    </div>
                  );
                })}
              </div>
            </div>
          )}

          {/* Sanitized report.md Preview */}
          {detail?.report_markdown && (
            <div className="ck-card" data-testid="lab-report-markdown-preview">
              <div className="ck-card-title">
                <span>Sanitized Verified Report (report.md)</span>
                <span className="ck-pill ck-pill-l2">0 host paths</span>
              </div>
              <pre className="ck-md-preview">{detail.report_markdown}</pre>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
