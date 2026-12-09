import { memo, useEffect, useRef, useState } from 'react';
import {
  AlertTriangle,
  CheckCircle2,
  Clock,
  Cpu,
  Download,
  FileText,
  Play,
  RefreshCw,
  Server,
  Square,
  Terminal,
  XCircle,
} from 'lucide-react';
import type { CockpitArtifactPayload } from '../cockpitModel';
import { buildTrackBArtifactPayload, computeCartridgeBarPcts, isTrackBRunActive } from './trackBApi';
import type { UseTrackBRunsResult } from './useTrackBRuns';
import './trackB.css';

interface ParallelRepoFactoryPanelProps {
  trackB: UseTrackBRunsResult;
  onOpenArtifact: (payload: CockpitArtifactPayload) => void;
  onNotify: (message: string) => void;
}

function statusPillClass(status: string): string {
  switch (status) {
    case 'completed':
      return 'ck-pill-l2';
    case 'running':
      return 'ck-pill-l1';
    case 'queued_ssh':
    case 'queued':
      return 'ck-pill-amber';
    case 'failed':
      return 'ck-pill-danger';
    default:
      return 'ck-pill-muted';
  }
}

function dispositionClass(disp: string): string {
  switch (disp) {
    case 'DIRECT_PORT':
      return 'ck-pill-l2';
    case 'ADAPT_SYNTH':
      return 'ck-pill-l1';
    case 'REPLACE_CORE':
      return 'ck-pill-l3';
    default:
      return 'ck-pill-muted';
  }
}

export const ParallelRepoFactoryPanel = memo(function ParallelRepoFactoryPanel({
  trackB,
  onOpenArtifact,
  onNotify,
}: ParallelRepoFactoryPanelProps) {
  const [repoUrl, setRepoUrl] = useState('https://github.com/Eriskii/erisinky');
  const [synthesisMode, setSynthesisMode] = useState('guided_x86');
  const [modelFilename, setModelFilename] = useState('Qwen2.5-1.5B-Instruct-Q4_K_M.gguf');
  const [useCachedRepo, setUseCachedRepo] = useState(true);
  const [endpointDraft, setEndpointDraft] = useState(trackB.apiBase);

  const terminalRef = useRef<HTMLDivElement | null>(null);

  useEffect(() => {
    setEndpointDraft(trackB.apiBase);
  }, [trackB.apiBase]);

  // Sync default model selector when SSH preflight discovers staged models
  useEffect(() => {
    const models = trackB.preflight?.staged_models ?? [];
    if (models.length > 0 && !models.some((m) => m.filename === modelFilename)) {
      setModelFilename(models[0].filename);
    }
  }, [modelFilename, trackB.preflight?.staged_models]);

  // Auto-scroll live terminal as SSE events arrive
  useEffect(() => {
    if (terminalRef.current) {
      terminalRef.current.scrollTop = terminalRef.current.scrollHeight;
    }
  }, [trackB.selectedLogs.length]);

  const handleLaunch = async () => {
    const created = await trackB.launchRun({
      repo_url: repoUrl.trim() || 'https://github.com/Eriskii/erisinky',
      synthesis_mode: synthesisMode,
      model_filename: modelFilename,
      use_cached_repo: useCachedRepo,
    });
    if (created) {
      onNotify(`Launched parallel Track B run ${created.run_id}`);
    } else {
      onNotify('Failed to launch Track B run — check standalone orchestrator (:18400)');
    }
  };

  const handleOpenTrackBArtifact = async (runId: string, filename: string) => {
    try {
      const art = await trackB.fetchArtifact(runId, filename);
      onOpenArtifact(buildTrackBArtifactPayload(art));
    } catch (err) {
      onNotify(err instanceof Error ? err.message : `Unable to open ${filename}`);
    }
  };

  const handleCancel = async (runId: string) => {
    try {
      await trackB.cancelRun(runId);
      onNotify(`Cancelled ${runId} and triggered remote PID cleanup`);
    } catch (err) {
      onNotify(err instanceof Error ? err.message : `Cancel failed for ${runId}`);
    }
  };

  const handleDownloadJson = () => {
    if (!run?.report) return;
    const blob = new Blob([JSON.stringify(run.report, null, 2)], { type: 'application/json;charset=utf-8' });
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${run.run_id}-report.json`;
    document.body.appendChild(a);
    a.click();
    document.body.removeChild(a);
    window.setTimeout(() => URL.revokeObjectURL(url), 500);
    onNotify(`Downloaded ${run.run_id}-report.json`);
  };

  const pf = trackB.preflight;
  const run = trackB.selectedRun;
  const report = run?.report ?? null;
  const metrics = report?.metrics;
  const cart = report?.cartridge_benchmark;
  const guards = report?.guards;
  const suiteA = report?.suite_a_results ?? [];
  const cartBars = computeCartridgeBarPcts(cart?.cold_ttft_ms, cart?.warm_ttft_ms, cart?.restore_ms);

  return (
    <div className="ck-tb-root" data-testid="track-b-panel">
      {/* Offline / Endpoint Configuration Banner */}
      {!trackB.online && (
        <div className="ck-tb-offline-banner" role="alert" data-testid="track-b-offline-banner">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, minWidth: 0 }}>
            <AlertTriangle size={15} />
            <span>
              <strong>Track B Standalone Orchestrator Offline:</strong> Could not reach{' '}
              <code className="ck-mono">{trackB.apiBase}</code>. Start the standalone service (
              <code className="ck-mono">uvicorn orchestrator.main:app --port 18400</code>) — Track A tabs remain unaffected.
            </span>
          </div>
          <div className="ck-tb-endpoint-form">
            <input
              type="text"
              className="ck-tb-input ck-mono"
              value={endpointDraft}
              onChange={(e) => setEndpointDraft(e.target.value)}
              aria-label="Track B Orchestrator URL"
              style={{ width: 220 }}
            />
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              onClick={() => {
                trackB.setApiBase(endpointDraft);
                void trackB.refreshPreflight();
                void trackB.refreshRuns();
              }}
            >
              <RefreshCw size={12} /> Connect
            </button>
          </div>
        </div>
      )}

      {/* 1. Top Parallel Launch Bar */}
      <section className="ck-card ck-tb-launch-card" data-testid="track-b-launch-bar">
        <div className="ck-tb-launch-header">
          <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
            <span className="ck-pill ck-pill-l1">TRACK B · STANDALONE BACKEND (:18400)</span>
            <span
              className={`ck-pill ${pf?.reachable ? 'ck-pill-l2' : 'ck-pill-muted'}`}
              data-testid="track-b-target-pill"
            >
              <Server size={11} aria-hidden />
              {pf?.reachable
                ? `● ${pf.hostname ?? 'Remote x86'} · ssh ${pf.ssh_target} · ${pf.cpu_model ?? pf.arch} · ${pf.total_ram_gib ?? '?'} GiB · RTT ${pf.ssh_rtt_ms ?? '?'} ms`
                : `○ Remote SSH Target · tcpuser01@100.95.174.50 (${trackB.preflightLoading ? 'Probing…' : 'Pending'})`}
            </span>
          </div>
          <div style={{ display: 'flex', alignItems: 'center', gap: 6 }}>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              onClick={() => void trackB.refreshPreflight()}
              disabled={trackB.preflightLoading}
              data-testid="track-b-recheck-ssh"
            >
              <RefreshCw size={12} className={trackB.preflightLoading ? 'ck-spin' : ''} />
              <span>Re-check SSH</span>
            </button>
          </div>
        </div>

        <div className="ck-tb-launch-controls">
          <label className="ck-tb-field ck-tb-field-grow">
            <span className="ck-tb-label">Source GitHub Repository</span>
            <input
              type="text"
              className="ck-tb-input ck-mono"
              value={repoUrl}
              onChange={(e) => setRepoUrl(e.target.value)}
              placeholder="https://github.com/Eriskii/erisinky"
              data-testid="track-b-repo-input"
            />
          </label>

          <label className="ck-tb-field">
            <span className="ck-tb-label">Staged Remote GGUF Weight</span>
            <select
              className="ck-tb-select ck-mono"
              value={modelFilename}
              onChange={(e) => setModelFilename(e.target.value)}
              data-testid="track-b-model-select"
            >
              {(pf?.staged_models ?? []).length > 0 ? (
                pf!.staged_models.map((m) => (
                  <option key={m.filename} value={m.filename}>
                    {m.filename} ({m.size_mb} MB)
                  </option>
                ))
              ) : (
                <option value={modelFilename}>{modelFilename}</option>
              )}
            </select>
          </label>

          <label className="ck-tb-field">
            <span className="ck-tb-label">Synthesis Mode</span>
            <select
              className="ck-tb-select"
              value={synthesisMode}
              onChange={(e) => setSynthesisMode(e.target.value)}
              data-testid="track-b-mode-select"
            >
              <option value="guided_x86">Guided x86 Synthesis</option>
              <option value="experimental_rust_helper">Experimental + Rust Helper</option>
            </select>
          </label>

          <label className="ck-tb-checkbox">
            <input
              type="checkbox"
              checked={useCachedRepo}
              onChange={(e) => setUseCachedRepo(e.target.checked)}
            />
            <span>Local Mirror (demo-safe)</span>
          </label>

          <button
            type="button"
            className="ck-btn ck-btn-l1 ck-tb-launch-btn"
            onClick={() => void handleLaunch()}
            disabled={!trackB.online || trackB.launching}
            data-testid="track-b-launch-btn"
          >
            <Play size={13} aria-hidden />
            <span>{trackB.launching ? 'Launching…' : 'Launch Parallel Run'}</span>
          </button>
        </div>
      </section>

      {/* 2. Main Split: Left Parallel Queue + Right Selected Run Inspector */}
      <div className="ck-tb-split">
        {/* Left Column: Parallel Runs Queue */}
        <aside className="ck-card ck-tb-queue" data-testid="track-b-queue">
          <div className="ck-card-title">
            <span>Parallel Runs Queue ({trackB.runs.length})</span>
            <span className="ck-pill ck-pill-muted">{trackB.activeCount} active</span>
          </div>
          <p className="ck-tb-muted-note">
            Stages 1–4 run concurrently locally; Stage 5 serializes cleanly on the remote x86 SSH lock.
          </p>

          <div className="ck-tb-queue-list">
            {trackB.runs.length === 0 ? (
              <div className="ck-tb-empty">
                No Track B runs yet. Click <strong>Launch Parallel Run</strong> (twice for concurrent queue demo).
              </div>
            ) : (
              trackB.runs.map((item) => {
                const selected = item.run_id === run?.run_id;
                const active = isTrackBRunActive(item.status);
                const tps = item.report?.metrics?.decode_tokens_per_second;
                const speedup = item.report?.cartridge_benchmark?.speedup_ttft;
                return (
                  <div
                    key={item.run_id}
                    className={`ck-tb-run-card ${selected ? 'is-selected' : ''}`}
                    onClick={() => trackB.selectRun(item.run_id)}
                    role="button"
                    tabIndex={0}
                    onKeyDown={(e) => {
                      if (e.key === 'Enter' || e.key === ' ') {
                        e.preventDefault();
                        trackB.selectRun(item.run_id);
                      }
                    }}
                    data-testid={`track-b-run-${item.run_id}`}
                  >
                    <div className="ck-tb-run-top">
                      <span className="ck-mono ck-tb-run-id">{item.run_id}</span>
                      <span className={`ck-pill ${statusPillClass(item.status)}`} style={{ fontSize: 10 }}>
                        {item.status.toUpperCase()}
                      </span>
                    </div>
                    <div className="ck-tb-run-repo ck-mono" title={item.repo_url}>
                      {item.repo_url.replace(/^https?:\/\/github\.com\//, '')}
                    </div>
                    <div className="ck-tb-run-meta">
                      <span>Stage: {item.current_stage}</span>
                      {tps != null && <span>{tps} tok/s</span>}
                      {speedup != null && <span>{speedup}× KV</span>}
                    </div>
                    {active && (
                      <div className="ck-tb-run-actions">
                        <button
                          type="button"
                          className="ck-btn ck-btn-ghost"
                          style={{ padding: '2px 8px', fontSize: 10.5 }}
                          onClick={(e) => {
                            e.stopPropagation();
                            void handleCancel(item.run_id);
                          }}
                        >
                          <Square size={10} /> Cancel
                        </button>
                      </div>
                    )}
                  </div>
                );
              })
            )}
          </div>
        </aside>

        {/* Right Column: Live Run Inspector */}
        <div className="ck-tb-inspector" data-testid="track-b-inspector">
          {!run ? (
            <div className="ck-card ck-tb-empty">
              Select a run from the left queue or launch a new parallel Track B run.
            </div>
          ) : (
            <>
              {/* 5-Stage Pipeline Rail */}
              <section className="ck-card">
                <div className="ck-card-title">
                  <span>
                    5-Stage Pipeline · <code className="ck-mono">{run.run_id}</code>
                  </span>
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    {run.commit_sha && (
                      <span className="ck-pill ck-pill-muted ck-mono">commit {run.commit_sha.slice(0, 8)}</span>
                    )}
                    {run.release_sha256 && (
                      <span className="ck-pill ck-pill-l1 ck-mono">seal {run.release_sha256.slice(0, 10)}…</span>
                    )}
                    {run.report_sha256 && (
                      <span className="ck-pill ck-pill-l2 ck-mono">report {run.report_sha256.slice(0, 10)}…</span>
                    )}
                  </div>
                </div>

                <div className="ck-tb-stage-rail">
                  {(run.stages ?? []).map((st) => (
                    <div key={st.stage_id} className={`ck-tb-stage-step is-${st.status}`}>
                      <div className="ck-tb-stage-head">
                        <span className="ck-tb-stage-name">{st.stage_label}</span>
                        {st.status === 'completed' && <CheckCircle2 size={13} color="#059669" />}
                        {st.status === 'failed' && <XCircle size={13} color="#dc2626" />}
                        {(st.status === 'running' || st.status === 'queued_ssh') && (
                          <Clock size={13} color="#2563eb" />
                        )}
                      </div>
                      <div className="ck-tb-stage-detail" title={st.detail}>
                        {st.detail || st.status}
                      </div>
                      {st.artifact_filename && (
                        <button
                          type="button"
                          className="ck-src-btn"
                          style={{ marginTop: 6 }}
                          onClick={() => void handleOpenTrackBArtifact(run.run_id, st.artifact_filename!)}
                        >
                          <FileText size={10} /> {st.artifact_filename}
                        </button>
                      )}
                    </div>
                  ))}
                </div>
              </section>

              {/* Remote Hardware Test Report KPIs (Honest Measurement) */}
              <section className="ck-card" data-testid="track-b-report-panel">
                <div className="ck-card-title">
                  <span>
                    <Cpu size={14} style={{ verticalAlign: '-2px', marginRight: 6 }} />
                    Remote Hardware Verification Report
                  </span>
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                    {['report.md', 'report.json', 'measurement-record.json', 'remote_exec.log'].map((fname) => {
                      const hasArt = (run.artifacts ?? []).some((a) => a.filename === fname);
                      if (!hasArt) return null;
                      return (
                        <button
                          key={fname}
                          type="button"
                          className="ck-src-btn ck-src-btn-l2"
                          onClick={() => void handleOpenTrackBArtifact(run.run_id, fname)}
                        >
                          <FileText size={10} /> {fname}
                        </button>
                      );
                    })}
                  </div>
                </div>

                {run.status === 'failed' && run.error_message && (
                  <div className="ck-tb-error-box">
                    <strong>Outcome: FAILED</strong> — {run.error_message}
                  </div>
                )}

                <div className="ck-tb-kpi-grid">
                  <div className="ck-tb-kpi-card">
                    <span className="ck-tb-kpi-label">Decode Throughput</span>
                    <strong className="ck-mono ck-tb-kpi-value">
                      {metrics?.decode_tokens_per_second != null
                        ? `${metrics.decode_tokens_per_second} tok/s`
                        : 'Pending / N/A'}
                    </strong>
                    <span className="ck-tb-kpi-sub">
                      {metrics?.client_ttft_ms != null
                        ? `Suite A median TTFT ${metrics.client_ttft_ms} ms`
                        : 'Awaiting remote execution'}
                    </span>
                  </div>

                  <div className="ck-tb-kpi-card">
                    <span className="ck-tb-kpi-label">KV Cartridge Cold → Warm</span>
                    <strong className="ck-mono ck-tb-kpi-value">
                      {cart?.speedup_ttft != null ? `${cart.speedup_ttft}× TTFT` : 'Pending / N/A'}
                    </strong>
                    <span className="ck-tb-kpi-sub">
                      {cart?.cold_ttft_ms != null && cart?.warm_ttft_ms != null
                        ? `${cart.cold_ttft_ms} ms → ${cart.warm_ttft_ms} ms (+${cart.restore_ms ?? 0} ms restore)`
                        : 'Disk save → erase → restore'}
                    </span>
                  </div>

                  <div className="ck-tb-kpi-card">
                    <span className="ck-tb-kpi-label">Peak RSS vs Guard</span>
                    <strong className="ck-mono ck-tb-kpi-value">
                      {guards?.peak_rss_gib != null
                        ? `${guards.peak_rss_gib} / ${guards.max_rss_gib ?? '?'} GiB`
                        : 'Pending / N/A'}
                    </strong>
                    <span className="ck-tb-kpi-sub">
                      {guards?.rss_guard_passed === true
                        ? `PASS (${guards.rss_samples ?? 0} psutil samples)`
                        : guards?.rss_guard_passed === false
                          ? 'BREACHED'
                          : 'Process-tree RSS monitor'}
                    </span>
                  </div>

                  <div className="ck-tb-kpi-card">
                    <span className="ck-tb-kpi-label">Deterministic Parity</span>
                    <strong className="ck-mono ck-tb-kpi-value">
                      {guards?.deterministic_parity ?? 'Pending / N/A'}
                    </strong>
                    <span className="ck-tb-kpi-sub">
                      {report?.config?.compute_backend ?? 'temp=0, seed=42 exact check'}
                    </span>
                  </div>
                </div>

                {/* Auto-rendered Readable Report directly from report.json */}
                {report && (
                  <div className="ck-tb-readable-report" data-testid="track-b-readable-report">
                    <div className="ck-tb-report-bar">
                      <div className="ck-tb-report-facts">
                        <span className={`ck-pill ${report.outcome === 'completed' ? 'ck-pill-l2' : 'ck-pill-danger'}`}>
                          {report.outcome.toUpperCase()}
                        </span>
                        <span>
                          <strong>Host:</strong>{' '}
                          <code className="ck-mono">
                            {report.hardware?.hostname ?? 'remote'} ({report.hardware?.arch ?? 'x86_64'})
                          </code>
                        </span>
                        <span>
                          <strong>CPU:</strong> {report.hardware?.cpu_model ?? 'x86_64'} ({report.config?.threads ?? '?'} /{' '}
                          {report.hardware?.cpu_count_logical ?? '?'}T)
                        </span>
                        {report.model?.filename && (
                          <span>
                            <strong>Model:</strong> <code className="ck-mono">{report.model.filename}</code> (
                            {report.model.size_gib ?? '?'} GiB, GGUF v{report.model.version ?? '?'},{' '}
                            {report.model.tensor_count ?? '?'} tensors)
                          </span>
                        )}
                        {metrics?.startup_load_ms != null && (
                          <span>
                            <strong>Startup:</strong> <code className="ck-mono">{metrics.startup_load_ms} ms</code>
                          </span>
                        )}
                        {metrics?.p99_tail_latency_ms != null && (
                          <span>
                            <strong>P99:</strong> <code className="ck-mono">{metrics.p99_tail_latency_ms} ms</code>
                          </span>
                        )}
                        <span>
                          <strong>Bundle Seal:</strong>{' '}
                          {report.bundle_sha256_verified ? 'Verified ✓' : 'Unverified'}
                        </span>
                        {report.cleanup?.port_closed != null && (
                          <span>
                            <strong>Cleanup:</strong> {report.cleanup.port_closed ? 'Ports Closed ✓' : 'Check Ports'}
                          </span>
                        )}
                      </div>
                      <button
                        type="button"
                        className="ck-btn ck-btn-ghost"
                        style={{ padding: '4px 10px', fontSize: 11, flexShrink: 0 }}
                        onClick={handleDownloadJson}
                      >
                        <Download size={11} aria-hidden /> Download JSON
                      </button>
                    </div>

                    {/* Readable KV Cartridge Cold vs Warm Comparison */}
                    {cart && cart.cold_ttft_ms != null && cart.warm_ttft_ms != null && (
                      <div className="ck-tb-subcard">
                        <div className="ck-tb-subcard-head">
                          <strong>
                            Suite B · Disk-Persisted KV Cartridge ({cart.cartridge_filename ?? 'cartridge.bin'} ·{' '}
                            {cart.cartridge_size_mb ?? '?'} MiB)
                          </strong>
                          <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                            {cart.slot_erased_between_runs && (
                              <span className="ck-pill ck-pill-muted">RAM Erased Between Runs</span>
                            )}
                            {cart.output_exact_match && (
                              <span className="ck-pill ck-pill-l2">Cold/Warm Output Exact Match ✓</span>
                            )}
                            {cart.speedup_e2e_incl_restore != null && (
                              <span className="ck-pill ck-pill-l1 ck-mono">
                                {cart.speedup_ttft}× TTFT · {cart.speedup_e2e_incl_restore}× E2E
                              </span>
                            )}
                          </div>
                        </div>

                        <div className="ck-tb-compare-bars">
                          <div className="ck-tb-bar-row">
                            <span className="ck-tb-bar-label">Cold Prefill (Empty Slot)</span>
                            <div className="ck-tb-bar-track">
                              <div className="ck-tb-bar-fill is-cold" style={{ width: `${cartBars.coldPct}%` }} />
                            </div>
                            <span className="ck-mono ck-tb-bar-val">{cart.cold_ttft_ms} ms</span>
                          </div>
                          <div className="ck-tb-bar-row">
                            <span className="ck-tb-bar-label">Warm (Disk Restore + TTFT)</span>
                            <div className="ck-tb-bar-track">
                              <div
                                className="ck-tb-bar-fill is-restore"
                                style={{ width: `${cartBars.restorePct}%` }}
                                title={`Disk restore: ${cart.restore_ms ?? 0} ms`}
                              />
                              <div
                                className="ck-tb-bar-fill is-warm"
                                style={{ width: `${cartBars.warmPct}%` }}
                                title={`Warm TTFT: ${cart.warm_ttft_ms} ms`}
                              />
                            </div>
                            <span className="ck-mono ck-tb-bar-val">
                              {cart.warm_ttft_ms} ms (+{cart.restore_ms ?? 0} ms restore)
                            </span>
                          </div>
                        </div>

                        {(cart.cold_output_preview || cart.warm_output_preview) && (
                          <div className="ck-tb-output-pair">
                            <div className="ck-tb-output-box">
                              <div className="ck-tb-output-title">Cold Run Output Excerpt</div>
                              <pre className="ck-mono">{cart.cold_output_preview}</pre>
                            </div>
                            <div className="ck-tb-output-box">
                              <div className="ck-tb-output-title">Disk-Restored Warm Output Excerpt</div>
                              <pre className="ck-mono">{cart.warm_output_preview}</pre>
                            </div>
                          </div>
                        )}
                      </div>
                    )}

                    {/* Readable Suite A Per-Prompt Breakdown */}
                    {suiteA.length > 0 && (
                      <div className="ck-tb-subcard">
                        <div className="ck-tb-subcard-head">
                          <strong>Suite A · Per-Prompt Measured Results ({suiteA.length} prompts, temp=0, seed=42)</strong>
                          {guards?.parity_output_sample && (
                            <span className="ck-mono" style={{ fontSize: 10.5, color: '#059669' }}>
                              Parity sample: &quot;{guards.parity_output_sample.slice(0, 48)}&quot;
                            </span>
                          )}
                        </div>
                        <div className="ck-tb-table-wrap">
                          <table className="ck-tb-table ck-tb-compact-table">
                            <thead>
                              <tr>
                                <th>Prompt</th>
                                <th>Category</th>
                                <th>TTFT</th>
                                <th>Decode</th>
                                <th>Tokens</th>
                                <th>Total</th>
                                <th>Actual Model Output</th>
                              </tr>
                            </thead>
                            <tbody>
                              {suiteA.map((row) => (
                                <tr key={row.id}>
                                  <td className="ck-mono" style={{ fontWeight: 700, whiteSpace: 'nowrap' }}>
                                    {row.id}
                                  </td>
                                  <td>
                                    <span className="ck-pill ck-pill-muted" style={{ fontSize: 10 }}>
                                      {row.category ?? 'general'}
                                    </span>
                                  </td>
                                  <td className="ck-mono" style={{ whiteSpace: 'nowrap' }}>
                                    {row.client_ttft_ms} ms
                                  </td>
                                  <td className="ck-mono" style={{ whiteSpace: 'nowrap', fontWeight: 700, color: '#059669' }}>
                                    {row.decode_tokens_per_second} tok/s
                                  </td>
                                  <td className="ck-mono">{row.tokens_generated}</td>
                                  <td className="ck-mono" style={{ whiteSpace: 'nowrap' }}>
                                    {row.total_ms} ms
                                  </td>
                                  <td className="ck-tb-output-cell ck-mono">{row.output_preview ?? '—'}</td>
                                </tr>
                              ))}
                            </tbody>
                          </table>
                        </div>
                      </div>
                    )}
                  </div>
                )}
              </section>

              {/* Hardware Compatibility Gap Matrix */}
              {run.gap_matrix && (
                <section className="ck-card" data-testid="track-b-gap-matrix">
                  <div className="ck-card-title">
                    <span>
                      Hardware Compatibility Gap Matrix ({run.gap_matrix.source_platform} →{' '}
                      {run.gap_matrix.target_host})
                    </span>
                    <span className="ck-pill ck-pill-muted ck-mono">
                      threads={run.gap_matrix.recommended_threads} · guard={run.gap_matrix.memory_guard_gib} GiB
                    </span>
                  </div>
                  <div className="ck-tb-table-wrap">
                    <table className="ck-tb-table">
                      <thead>
                        <tr>
                          <th>Subsystem</th>
                          <th>Source ({run.gap_matrix.source_platform})</th>
                          <th>Target ({run.gap_matrix.compute_profile})</th>
                          <th>Disposition</th>
                        </tr>
                      </thead>
                      <tbody>
                        {run.gap_matrix.subsystems.map((sub) => (
                          <tr key={sub.subsystem}>
                            <td>
                              <strong>{sub.subsystem}</strong>
                              <div className="ck-tb-table-sub">{sub.rationale}</div>
                            </td>
                            <td>{sub.source_impl}</td>
                            <td>{sub.target_impl}</td>
                            <td>
                              <span className={`ck-pill ${dispositionClass(sub.disposition)}`}>
                                {sub.disposition}
                              </span>
                            </td>
                          </tr>
                        ))}
                      </tbody>
                    </table>
                  </div>
                </section>
              )}

              {/* Live Stream Terminal */}
              <section className="ck-card" data-testid="track-b-terminal">
                <div className="ck-card-title">
                  <span>
                    <Terminal size={13} style={{ verticalAlign: '-2px', marginRight: 6 }} />
                    Live SSE Stream Terminal ({trackB.selectedLogs.length} lines)
                  </span>
                  <span className="ck-pill ck-pill-muted ck-mono">{run.status}</span>
                </div>
                <div className="ck-tb-terminal ck-mono" ref={terminalRef}>
                  {trackB.selectedLogs.length === 0 ? (
                    <div style={{ color: '#94a3b8' }}>Waiting for live pipeline &amp; SSH log lines…</div>
                  ) : (
                    trackB.selectedLogs.map((ev) => (
                      <div key={ev.seq} className="ck-tb-log-line">
                        <span className="ck-tb-log-stage">[{ev.stage_id || 'sys'}]</span>{' '}
                        <span>{ev.message}</span>
                      </div>
                    ))
                  )}
                </div>
              </section>
            </>
          )}
        </div>
      </div>
    </div>
  );
});
