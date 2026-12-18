import { useState, type ReactNode } from 'react';
import { FileText } from 'lucide-react';
import { cockpitApi, type CockpitLineage, type CockpitSnapshot, type LiveBenchmarkPoint } from './cockpitApi';
import {
  formatHumanMachineId,
  resolveActiveHardwareProfile,
  type CockpitArtifactKind,
  type CockpitLoopTab,
  type HardwareProfileId,
} from './cockpitModel';
import { CdrWaveIntakeCard } from './CdrWaveIntakeCard';
import { CompiledTaskGraphCard } from './CompiledTaskGraphCard';
import { CopyableIdBadge } from './CopyableIdBadge';
import { WaveAttemptHistory } from './WaveAttemptHistory';

export type FactorySubTab = 'summary' | 'intent' | 'planner' | 'scheduler';

interface FactoryOverviewPanelProps {
  snapshot: CockpitSnapshot | null;
  selectedPoint?: LiveBenchmarkPoint | null;
  selectedLineage?: CockpitLineage | null;
  launcherProfile: HardwareProfileId;
  subTab: FactorySubTab;
  onChangeSubTab: (sub: FactorySubTab) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  renderStage?: (stage: 'intent' | 'planner' | 'scheduler') => ReactNode;
}

function formatBytes(bytes?: number | null): string {
  if (typeof bytes !== 'number' || !Number.isFinite(bytes) || bytes < 0) return '—';
  if (bytes < 1024) return `${bytes} B`;
  if (bytes < 1024 * 1024) return `${(bytes / 1024).toFixed(1)} KB`;
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`;
}

export function FactoryOverviewPanel({
  snapshot,
  selectedPoint,
  selectedLineage,
  launcherProfile,
  subTab,
  onChangeSubTab,
  onNavigate,
  onOpenArtifact,
  renderStage,
}: FactoryOverviewPanelProps) {
  const [classicStage, setClassicStage] = useState<'intent' | 'planner' | 'scheduler' | null>(null);

  if (classicStage && renderStage) {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 10 }}>
        <div
          className="ck-card"
          style={{ padding: '9px 14px', display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}
        >
          <span style={{ fontSize: 12, fontWeight: 700, color: '#0f172a' }}>
            Classic Studio Stage Inspector ({classicStage})
          </span>
          <button
            type="button"
            className="ck-btn ck-btn-l1"
            style={{ padding: '4px 10px', fontSize: 11 }}
            onClick={() => setClassicStage(null)}
          >
            ← Back to Cockpit View
          </button>
        </div>
        <div className="ck-embedded-stage" data-testid={`cockpit-factory-stage-${classicStage}`}>
          {renderStage(classicStage)}
        </div>
      </div>
    );
  }

  const factoryLoop = snapshot?.loops.factory;
  const fKpi = snapshot?.kpi.factory;
  const intents = (factoryLoop?.intents ?? []) as Array<Record<string, unknown>>;
  const plans = (factoryLoop?.plans ?? []) as Array<Record<string, unknown>>;
  const schedRuns = factoryLoop?.scheduler_runs ?? [];
  const activeGraph = factoryLoop?.active_graph ?? null;
  const activeContract = factoryLoop?.active_contract ?? null;
  const latestIntent = intents[0];
  const latestPlan = plans[0];
  const latestRun = schedRuns[0];
  const deliveries = snapshot?.deliveries ?? [];
  const series = snapshot?.live_benchmark.series ?? [];
  const tlcPct =
    typeof fKpi?.tlc_pass_rate === 'number' ? `${(fKpi.tlc_pass_rate * 100).toFixed(0)}%` : 'N/A';

  const activeProfile = resolveActiveHardwareProfile(snapshot).profile;
  const modelName = activeProfile.modelLabel.split(' ')[0];

  const activeIntentRawId =
    selectedLineage?.intent_run_id ??
    selectedPoint?.intent_run_id ??
    activeContract?.intent_id ??
    (latestIntent?.id ? String(latestIntent.id) : null);
  const activePlanRawId =
    selectedLineage?.plan_id ??
    selectedPoint?.plan_id ??
    activeGraph?.plan_id ??
    (latestPlan?.id ? String(latestPlan.id) : null);
  const activeRunRawId =
    selectedLineage?.scheduler_run_id ??
    selectedPoint?.run_id ??
    (latestRun?.run_id ? String(latestRun.run_id) : null);
  const activeTaskRawId =
    selectedLineage?.task_id ??
    selectedPoint?.task_id ??
    activeGraph?.task_id ??
    activeContract?.task_id ??
    (latestRun?.task_id ? String(latestRun.task_id) : null);
  const activeReleaseDigest =
    selectedPoint?.release_digest ??
    selectedLineage?.deliveries?.[0]?.release_digest ??
    deliveries.find((d) => d.release_digest)?.release_digest ??
    null;
  const activeLabReqRawId =
    selectedPoint?.lab_request_id ??
    selectedLineage?.deliveries?.[0]?.lab_request_id ??
    deliveries.find((d) => d.lab_request_id)?.lab_request_id ??
    null;

  const activeIntentLabel = formatHumanMachineId(activeIntentRawId, {
    model: modelName,
    kind: 'intent',
    fallback: 'No active intent yet',
  });
  const activePlanLabel = formatHumanMachineId(activePlanRawId, {
    model: modelName,
    kind: 'plan',
    fallback: 'No compiled plan yet',
  });
  const activeRunLabel = formatHumanMachineId(activeRunRawId, {
    model: modelName,
    kind: 'run',
    fallback: 'No scheduler run yet',
  });
  const activeTaskLabel = formatHumanMachineId(activeTaskRawId, {
    model: modelName,
    kind: 'task',
    fallback: 'None assigned yet',
  });
  const activeLabReqLabel = formatHumanMachineId(activeLabReqRawId, {
    model: modelName,
    kind: 'lab',
    fallback: 'Pending handoff',
  });

  const runningSchedulers = schedRuns.filter((r) => String(r.state ?? '').toLowerCase() === 'running');
  const workspaceFiles = activeContract?.files ?? [];

  // ==================== SUB-TAB 1: INTENT ====================
  if (subTab === 'intent') {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-factory-intent">
        <CdrWaveIntakeCard
          cdrWaves={snapshot?.cdr_waves}
          continuousRuns={snapshot?.continuous_runs}
          defaultProfile={launcherProfile}
        />
        <WaveAttemptHistory runs={snapshot?.continuous_runs} />
        <div className="ck-grid-2">
          <div className="ck-card" style={{ borderTop: '3px solid #2563eb' }}>
            <div className="ck-card-title">
              <span>1. Intent Compiler — Active Contract</span>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <span className="ck-pill ck-pill-l1">
                  {fKpi?.active_intents
                    ? `${fKpi.active_intents} COMPILING`
                    : activeContract
                      ? 'Contract Loaded'
                      : 'Awaiting Wave'}
                </span>
                {renderStage && (
                  <button
                    type="button"
                    className="ck-btn ck-btn-ghost"
                    style={{ padding: '2px 8px', fontSize: 10 }}
                    onClick={() => setClassicStage('intent')}
                  >
                    Classic View ↗
                  </button>
                )}
              </div>
            </div>
            <div className="ck-kv-row">
              <span>Active Intent</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <strong style={{ color: '#1d4ed8' }}>{activeIntentLabel}</strong>
                <CopyableIdBadge value={activeIntentRawId} maxChars={16} />
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Task Scope</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <span>{activeTaskLabel}</span>
                {activeTaskRawId && activeTaskRawId !== activeIntentRawId && (
                  <CopyableIdBadge value={activeTaskRawId} maxChars={16} />
                )}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Contract Schema</span>
              <span className="ck-mono">{activeContract?.schema ?? 'intent.contract/2'}</span>
            </div>
            <div className="ck-kv-row">
              <span>Target Machine Profile</span>
              <span className="ck-mono">
                {activeProfile.shortName} · {modelName} · {activeProfile.peakBandwidthGBs} GB/s
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Hard Hardware Guards</span>
              <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                {activeProfile.memoryGuardLabel} · parity
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Recorded Studio Intents</span>
              <span className="ck-mono">
                {String(factoryLoop?.summary?.total_intents ?? intents.length)} recorded ·{' '}
                {fKpi?.active_intents ?? 0} running
              </span>
            </div>

            <div style={{ marginTop: 12 }} data-testid="factory-intent-workspace-files">
              <div style={{ fontSize: 11.5, fontWeight: 750, marginBottom: 6, color: '#0f172a' }}>
                Wave &amp; Intent Workspace Files
              </div>
              {workspaceFiles.length === 0 ? (
                <div
                  data-testid="factory-intent-files-empty"
                  style={{
                    padding: '12px 14px',
                    borderRadius: 8,
                    border: '1px dashed #cbd5e1',
                    background: '#f8fafc',
                    color: '#64748b',
                    fontSize: 11.5,
                  }}
                >
                  No workspace files recorded for this wave yet. Launch a wave above to inspect its compiled contract and artifact files.
                </div>
              ) : (
                <table className="ck-table">
                  <thead>
                    <tr>
                      <th>File</th>
                      <th>Role</th>
                      <th>Size</th>
                      <th>Inspect</th>
                    </tr>
                  </thead>
                  <tbody>
                    {workspaceFiles.map((file) => {
                      const isContract = file.role === 'intent.contract/2' || file.name.endsWith('contract.yaml');
                      const isGraph = file.role === 'factory.taskgraph/1' || file.name === 'graph.json';
                      const directUrl = file.wave_id
                        ? cockpitApi.waveArtifactUrl(file.wave_id, file.name)
                        : null;
                      return (
                        <tr key={`${file.wave_id ?? 'handoff'}:${file.name}`}>
                          <td className="ck-mono" style={{ fontWeight: 700 }}>{file.name}</td>
                          <td>
                            <span className={`ck-pill ${isContract ? 'ck-pill-l1' : isGraph ? 'ck-pill-l2' : 'ck-pill-muted'}`}>
                              {file.role}
                            </span>
                          </td>
                          <td className="ck-mono" style={{ fontSize: 11, color: '#64748b' }}>
                            {formatBytes(file.size_bytes)}
                          </td>
                          <td>
                            {directUrl ? (
                              <a
                                href={directUrl}
                                target="_blank"
                                rel="noreferrer"
                                className="ck-src-btn"
                                style={{ textDecoration: 'none' }}
                              >
                                <FileText size={10} aria-hidden />
                                <span>Open</span>
                              </a>
                            ) : (
                              <button
                                type="button"
                                className="ck-src-btn"
                                onClick={() => onOpenArtifact(isGraph ? 'plan_json' : 'intent_contract')}
                              >
                                <FileText size={10} aria-hidden />
                                <span>Inspect</span>
                              </button>
                            )}
                          </td>
                        </tr>
                      );
                    })}
                  </tbody>
                </table>
              )}
            </div>
          </div>

          <div className="ck-card" data-testid="factory-intent-contract-card">
            <div className="ck-card-title">
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                <span>Compiled Contract Specification ({activeContract?.filename ?? 'intent.contract/2'})</span>
                <span className={`ck-pill ${activeContract?.content ? 'ck-pill-l2' : 'ck-pill-muted'}`}>
                  {activeContract?.content ? `● LIVE · ${activeContract.source}` : 'NO CONTRACT YET'}
                </span>
              </div>
              {activeContract?.content && (
                <button
                  type="button"
                  className="ck-src-btn"
                  onClick={() => onOpenArtifact('intent_contract')}
                >
                  <FileText size={10} aria-hidden />
                  <span>Open {activeContract.filename}</span>
                </button>
              )}
            </div>
            {activeContract?.content ? (
              <pre
                className="ck-code-block"
                data-testid="factory-intent-contract-preview"
                style={{ maxHeight: 420, overflow: 'auto', whiteSpace: 'pre-wrap', wordBreak: 'break-word' }}
              >
                {activeContract.content}
              </pre>
            ) : (
              <div
                data-testid="factory-intent-contract-empty"
                style={{
                  padding: '24px 16px',
                  borderRadius: 8,
                  border: '1px dashed #cbd5e1',
                  background: '#f8fafc',
                  textAlign: 'center',
                  color: '#475569',
                }}
              >
                <div style={{ fontSize: 12.5, fontWeight: 700, color: '#0f172a' }}>
                  No compiled intent contract recorded yet
                </div>
                <div style={{ fontSize: 11.2, color: '#64748b', marginTop: 4 }}>
                  Launch a wave to compile a real <code className="ck-mono">intent.contract/2</code> specification from your prompt and hardware target.
                </div>
              </div>
            )}
          </div>
        </div>
      </div>
    );
  }

  // ==================== SUB-TAB 2: PLANNER ====================
  if (subTab === 'planner') {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-factory-planner">
        <div className="ck-grid-2">
          <div className="ck-card" style={{ borderTop: '3px solid #2563eb' }}>
            <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 6 }}>
              <span>2. Planner — Formal TaskGraph Verification</span>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
                <span className="ck-pill ck-pill-l2">TLC Pass Rate: {tlcPct}</span>
                {renderStage && (
                  <button
                    type="button"
                    className="ck-btn ck-btn-ghost"
                    style={{ padding: '2px 8px', fontSize: 10 }}
                    onClick={() => setClassicStage('planner')}
                  >
                    Classic View ↗
                  </button>
                )}
              </div>
            </div>
            <div className="ck-kv-row">
              <span>Active Plan</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <strong style={{ color: '#1d4ed8' }}>{activePlanLabel}</strong>
                <CopyableIdBadge value={activePlanRawId} maxChars={16} />
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Plan Schema</span>
              <span className="ck-mono">{activeGraph?.schema ?? 'factory.taskgraph/1'}</span>
            </div>
            <div className="ck-kv-row">
              <span>Total Compiled Plans</span>
              <span className="ck-mono">
                {String(factoryLoop?.summary?.total_plans ?? plans.length)} stored · {fKpi?.active_plans ?? 0} active
              </span>
            </div>
            <div className="ck-kv-row">
              <span>TLC Model Checker</span>
              <span style={{ color: activeGraph?.tlc_verified === false ? '#dc2626' : '#059669', fontWeight: 750 }}>
                {activeGraph?.tlc_verified === true
                  ? 'Passed (2-Pass Safety + Delivery)'
                  : activeGraph?.tlc_verified === false
                    ? 'Verification Failed'
                    : '2-Pass Safety + Delivery Verification'}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Handoff Target</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <span style={{ color: '#2563eb', fontWeight: 600 }}>Scheduler · {activeRunLabel}</span>
                <CopyableIdBadge value={activeRunRawId} maxChars={14} />
              </span>
            </div>
            <div style={{ display: 'flex', gap: 8, marginTop: 12 }}>
              <button
                type="button"
                className="ck-src-btn"
                style={{ padding: '5px 10px' }}
                onClick={() => onOpenArtifact('plan_json')}
              >
                <FileText size={11} aria-hidden />
                <span>Open graph.json</span>
              </button>
              <button
                type="button"
                className="ck-src-btn"
                style={{ padding: '5px 10px' }}
                onClick={() => onOpenArtifact('tlc_proof')}
              >
                <FileText size={11} aria-hidden />
                <span>Open tlc-verification.log</span>
              </button>
            </div>
          </div>

          <CompiledTaskGraphCard
            activeGraph={activeGraph}
            modelName={modelName}
            title="Compiled TaskGraph (Click Node to Inspect)"
            onOpenArtifact={onOpenArtifact}
            onNavigateScheduler={() => onChangeSubTab('scheduler')}
          />
        </div>

        <div className="ck-card">
          <div className="ck-card-title">
            <span>Compiled Plans Registry (Live Studio Planner Root)</span>
            <span className="ck-pill ck-pill-l1">{plans.length} Plans</span>
          </div>
          <div style={{ overflowX: 'auto' }}>
            <table className="ck-table">
              <thead>
                <tr>
                  <th>Plan</th>
                  <th>State</th>
                  <th>Requirements / Task</th>
                  <th>Output Artifact</th>
                </tr>
              </thead>
              <tbody>
                {plans.length === 0 ? (
                  <tr>
                    <td colSpan={4} style={{ textAlign: 'center', color: '#64748b', padding: 16 }}>
                      No Studio planner runs recorded in current root yet.
                    </td>
                  </tr>
                ) : (
                  plans.slice(0, 15).map((pl, idx) => {
                    const pid = String(pl.id ?? `plan-${idx}`);
                    const st = String(pl.state ?? 'recorded');
                    const ok = st === 'succeeded';
                    const reqId = pl.requirements_id ? String(pl.requirements_id) : pl.intent_run_id ? String(pl.intent_run_id) : null;
                    return (
                      <tr key={pid}>
                        <td>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                            <strong style={{ color: '#1d4ed8', fontSize: 11.5 }}>
                              {formatHumanMachineId(pid, { model: modelName, kind: 'plan' })}
                            </strong>
                            <CopyableIdBadge value={pid} maxChars={16} />
                          </div>
                        </td>
                        <td>
                          <span className={`ck-pill ${ok ? 'ck-pill-l2' : st === 'running' ? 'ck-pill-amber' : 'ck-pill-muted'}`}>
                            {st}
                          </span>
                        </td>
                        <td>
                          <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                            <span style={{ fontSize: 11, color: '#334155' }}>
                              {formatHumanMachineId(reqId, { model: modelName, kind: 'task', fallback: '—' })}
                            </span>
                            <CopyableIdBadge value={reqId} maxChars={14} />
                          </div>
                        </td>
                        <td>
                          <button type="button" className="ck-src-btn" onClick={() => onOpenArtifact('plan_json')}>
                            <FileText size={10} aria-hidden />
                            <span>graph.json</span>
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
      </div>
    );
  }

  // ==================== SUB-TAB 3: SCHEDULER ====================
  if (subTab === 'scheduler') {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-factory-scheduler">
        <div className="ck-grid-2">
          <div className="ck-card" style={{ borderTop: '3px solid #2563eb' }}>
            <div className="ck-card-title">
              <span>3. Scheduler — Runtime Frontier &amp; Seals</span>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <span className={`ck-pill ${runningSchedulers.length > 0 ? 'ck-pill-l2' : 'ck-pill-l1'}`}>
                  {runningSchedulers.length > 0 ? `LIVE · ${runningSchedulers.length} RUNNING` : `${fKpi?.sealed_release_count ?? 0} SEALED`}
                </span>
                {renderStage && (
                  <button
                    type="button"
                    className="ck-btn ck-btn-ghost"
                    style={{ padding: '2px 8px', fontSize: 10 }}
                    onClick={() => setClassicStage('scheduler')}
                  >
                    Classic View ↗
                  </button>
                )}
              </div>
            </div>
            <div className="ck-kv-row">
              <span>Active / Latest Scheduler Run</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <strong style={{ color: '#1d4ed8' }}>{activeRunLabel}</strong>
                <CopyableIdBadge value={activeRunRawId} maxChars={16} />
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Task Scope</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <span>{activeTaskLabel}</span>
                <CopyableIdBadge value={activeTaskRawId} maxChars={16} />
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Total Monitored Scheduler Runs</span>
              <span className="ck-mono">
                {schedRuns.length} tracked · {runningSchedulers.length} active right now
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Sealed Release Artifact</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6 }}>
                {activeReleaseDigest ? (
                  <CopyableIdBadge value={activeReleaseDigest} prefix="sha256" maxChars={18} />
                ) : (
                  <span style={{ color: '#64748b' }}>None sealed yet</span>
                )}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Lab Handoff Target</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <span style={{ color: '#059669', fontWeight: 600 }}>{activeLabReqLabel}</span>
                <CopyableIdBadge value={activeLabReqRawId} maxChars={14} />
              </span>
            </div>
            <div style={{ display: 'flex', gap: 8, marginTop: 12 }}>
              <button
                type="button"
                className="ck-src-btn"
                style={{ padding: '5px 10px' }}
                onClick={() => onOpenArtifact('release_manifest')}
              >
                <FileText size={11} aria-hidden />
                <span>Open factory.release.json</span>
              </button>
              <button
                type="button"
                className="ck-src-btn ck-src-btn-l2"
                style={{ padding: '5px 10px' }}
                onClick={() => onOpenArtifact('lab_mailbox')}
              >
                <FileText size={11} aria-hidden />
                <span>Open Lab Handoff Envelope</span>
              </button>
            </div>
          </div>

          <div className="ck-card">
            <div className="ck-card-title">
              <span>Active &amp; Recent Scheduler Runs</span>
              <span className="ck-pill ck-pill-l1">{schedRuns.length} Runs</span>
            </div>
            <div style={{ overflowX: 'auto', maxHeight: 280 }}>
              <table className="ck-table">
                <thead>
                  <tr>
                    <th>Task / Run</th>
                    <th>Store</th>
                    <th>Target</th>
                    <th>State</th>
                  </tr>
                </thead>
                <tbody>
                  {schedRuns.length === 0 ? (
                    <tr>
                      <td colSpan={4} style={{ textAlign: 'center', color: '#64748b', padding: 16 }}>
                        No scheduler runs discovered yet.
                      </td>
                    </tr>
                  ) : (
                    schedRuns.slice(0, 15).map((sr, idx) => {
                      const rid = String(sr.run_id ?? `run-${idx}`);
                      const tid = String(sr.task_id ?? rid);
                      const st = String(sr.state ?? 'recorded').toLowerCase();
                      const isLive = st === 'running';
                      const rejection = sr.last_evidence_rejection;
                      const targetDisplay = String(sr.target ?? '').trim();
                      return (
                        <tr key={rid} className={isLive ? 'winner-row' : ''}>
                          <td>
                            <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                              <strong style={{ fontSize: 11.5, color: '#0f172a' }}>
                                {formatHumanMachineId(tid, { model: modelName, kind: 'task' })}
                              </strong>
                              <CopyableIdBadge value={tid} maxChars={14} />
                            </div>
                            <div className="ck-mono" style={{ fontSize: 10, color: '#64748b', marginTop: 2 }}>
                              {sr.evidence_cursor !== undefined ? `cursor ${String(sr.evidence_cursor)} · rev ${String(sr.revision ?? 0)}` : ''}
                            </div>
                            {rejection && (
                              <details
                                data-testid="factory-runs-evidence-rejection"
                                data-variant={rid}
                                style={{ marginTop: 6, overflowWrap: 'anywhere' }}
                              >
                                <summary
                                  data-testid="factory-runs-evidence-rejection-summary"
                                  data-variant={rid}
                                  style={{ cursor: 'pointer' }}
                                >
                                  Last evidence rejection · {rejection.node_id} / {rejection.output}
                                </summary>
                                <time dateTime={rejection.observed_at}>
                                  {new Date(rejection.observed_at).toLocaleString()}
                                </time>
                                {rejection.unlinked_ids.length > 0 && (
                                  <div>No link to this node or its attempts · {rejection.unlinked_ids.join(', ')}</div>
                                )}
                                {rejection.stale_ids.length > 0 && (
                                  <div>Stale for that revision · {rejection.stale_ids.join(', ')}</div>
                                )}
                                {Object.entries(rejection.parent_observations).map(([id, parent]) => (
                                  <div key={id} data-testid="factory-runs-evidence-parent" data-variant={id}>
                                    For {id}, cite parent observation {parent}.
                                  </div>
                                ))}
                                {rejection.omitted_count > 0 && (
                                  <div>Additional IDs omitted · {rejection.omitted_count}</div>
                                )}
                              </details>
                            )}
                          </td>
                          <td className="ck-mono" style={{ fontSize: 10.5, color: '#475569' }}>
                            {String(sr.store_name ?? 'studio')}
                          </td>
                          <td className="ck-mono" style={{ fontSize: 10.5 }}>
                            {targetDisplay && targetDisplay !== '{}' ? targetDisplay : '—'}
                          </td>
                          <td>
                            <span className={`ck-pill ${isLive ? 'ck-pill-l2' : 'ck-pill-muted'}`}>
                              {isLive ? '● RUNNING' : st}
                            </span>
                          </td>
                        </tr>
                      );
                    })
                  )}
                </tbody>
              </table>
            </div>
          </div>
        </div>
      </div>
    );
  }

  // ==================== DEFAULT: PIPELINE SUMMARY ====================
  return (
    <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-factory-summary">
      <div className="ck-grid-3">
        <div
          className="ck-card"
          style={{ borderTop: '3px solid #2563eb', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
        >
          <div>
            <div className="ck-card-title">
              <span>1. Intent (Contract Compiler)</span>
              <span className="ck-pill ck-pill-l1">
                {fKpi?.active_intents ? `${fKpi.active_intents} RUNNING` : activeContract ? 'SEALED' : 'IDLE'}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Contract Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700 }}>{activeContract?.schema ?? 'intent.contract/2'}</span>
            </div>
            <div className="ck-kv-row">
              <span>Target Hardware</span>
              <span className="ck-mono">{activeProfile.shortName} · {modelName}</span>
            </div>
            <div className="ck-kv-row">
              <span>Hard Guards</span>
              <span className="ck-mono" style={{ color: '#059669' }}>{activeProfile.memoryGuardLabel}</span>
            </div>
            <div className="ck-kv-row">
              <span>Active Intent</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <span style={{ color: '#1d4ed8', fontWeight: 600 }}>{activeIntentLabel}</span>
                <CopyableIdBadge value={activeIntentRawId} maxChars={14} />
              </span>
            </div>
          </div>
          <div style={{ display: 'flex', gap: 6, marginTop: 10 }}>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ flex: 1 }}
              onClick={() => onChangeSubTab('intent')}
            >
              Inspect Contract →
            </button>
            <button
              type="button"
              className="ck-src-btn"
              style={{ padding: '6px 10px' }}
              onClick={() => onOpenArtifact('intent_contract')}
            >
              <FileText size={11} aria-hidden />
              <span>contract.yaml</span>
            </button>
          </div>
        </div>

        <div
          className="ck-card"
          style={{ borderTop: '3px solid #2563eb', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
        >
          <div>
            <div className="ck-card-title">
              <span>2. Planner (TaskGraph)</span>
              <span className="ck-pill ck-pill-l1">TLC {tlcPct}</span>
            </div>
            <div className="ck-kv-row">
              <span>Graph Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700 }}>{activeGraph?.schema ?? 'factory.taskgraph/1'}</span>
            </div>
            <div className="ck-kv-row">
              <span>Total Plans</span>
              <span className="ck-mono">{String(factoryLoop?.summary?.total_plans ?? plans.length)}</span>
            </div>
            <div className="ck-kv-row">
              <span>Compiled Nodes</span>
              <span className="ck-mono">{activeGraph ? `${activeGraph.node_count} nodes` : 'None yet'}</span>
            </div>
            <div className="ck-kv-row">
              <span>Latest Plan</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <span style={{ color: '#1d4ed8', fontWeight: 600 }}>{activePlanLabel}</span>
                <CopyableIdBadge value={activePlanRawId} maxChars={14} />
              </span>
            </div>
          </div>
          <div style={{ display: 'flex', gap: 6, marginTop: 10 }}>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ flex: 1 }}
              onClick={() => onChangeSubTab('planner')}
            >
              Inspect TaskGraph →
            </button>
            <button
              type="button"
              className="ck-src-btn"
              style={{ padding: '6px 10px' }}
              onClick={() => onOpenArtifact('plan_json')}
            >
              <FileText size={11} aria-hidden />
              <span>graph.json</span>
            </button>
          </div>
        </div>

        <div
          className="ck-card"
          style={{ borderTop: '3px solid #2563eb', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
        >
          <div>
            <div className="ck-card-title">
              <span>3. Scheduler (Build &amp; Seal)</span>
              <span className="ck-pill ck-pill-l2">
                {runningSchedulers.length > 0 ? `${runningSchedulers.length} RUNNING` : `${fKpi?.sealed_release_count ?? 0} SEALED`}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Release Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700 }}>factory.release/1</span>
            </div>
            <div className="ck-kv-row">
              <span>Monitored Runs</span>
              <span className="ck-mono">{schedRuns.length}</span>
            </div>
            <div className="ck-kv-row">
              <span>Deliveries Handed Off</span>
              <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                {fKpi?.delivery_count ?? deliveries.length}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Latest Run</span>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 5, flexWrap: 'wrap', justifyContent: 'flex-end' }}>
                <span style={{ color: '#1d4ed8', fontWeight: 600 }}>{activeRunLabel}</span>
                <CopyableIdBadge value={activeRunRawId} maxChars={14} />
              </span>
            </div>
          </div>
          <div style={{ display: 'flex', gap: 6, marginTop: 10 }}>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ flex: 1 }}
              onClick={() => onChangeSubTab('scheduler')}
            >
              Inspect Frontier →
            </button>
            <button
              type="button"
              className="ck-src-btn"
              style={{ padding: '6px 10px' }}
              onClick={() => onOpenArtifact('release_manifest')}
            >
              <FileText size={11} aria-hidden />
              <span>release.json</span>
            </button>
          </div>
        </div>
      </div>

      <CompiledTaskGraphCard
        activeGraph={activeGraph}
        modelName={modelName}
        title="Compiled TaskGraph Handoff Topology"
        compact
        onOpenArtifact={onOpenArtifact}
        onNavigateScheduler={() => onChangeSubTab('scheduler')}
      />

      <div className="ck-card" data-testid="factory-deliveries-ledger">
        <div className="ck-card-title">
          <span>Sealed Deliveries Ledger → Handed Off to Loop 2 Lab</span>
          <span className="ck-pill ck-pill-l1">{deliveries.length} Deliveries</span>
        </div>
        <div style={{ overflowX: 'auto' }}>
          <table className="ck-table">
            <thead>
              <tr>
                <th>Delivery / Task</th>
                <th>Intent</th>
                <th>Plan</th>
                <th>Release Digest</th>
                <th>Loop 2 Lab Handoff</th>
                <th>Outputs &amp; Action</th>
              </tr>
            </thead>
            <tbody>
              {deliveries.length === 0 ? (
                <tr>
                  <td colSpan={6} style={{ textAlign: 'center', color: '#64748b', padding: 18 }}>
                    No sealed deliveries recorded yet.
                  </td>
                </tr>
              ) : (
                [...deliveries].reverse().map((d) => {
                  const matchedPt = series.find((p) => p.delivery_id === d.delivery_id);
                  const blocked = d.valid === false || String(d.verdict ?? '').toLowerCase() === 'blocked';
                  const taskRaw = d.task_id ?? d.run_id ?? d.delivery_id;
                  return (
                    <tr key={d.delivery_id} className={d.winner ? 'winner-row' : blocked ? 'blocked-row' : ''}>
                      <td>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                          <strong style={{ color: '#0f172a' }}>
                            {formatHumanMachineId(taskRaw, { model: matchedPt?.model ?? modelName, kind: 'task' })}
                          </strong>
                          <span className="ck-pill ck-pill-muted" style={{ fontSize: 9.5 }}>{d.node_id}</span>
                          <CopyableIdBadge value={taskRaw} maxChars={14} />
                        </div>
                      </td>
                      <td>
                        {d.intent_run_id ? (
                          <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                            <span style={{ fontSize: 11 }}>{formatHumanMachineId(d.intent_run_id, { kind: 'intent' })}</span>
                            <CopyableIdBadge value={d.intent_run_id} maxChars={12} />
                          </div>
                        ) : (
                          <span style={{ color: '#94a3b8' }}>—</span>
                        )}
                      </td>
                      <td>
                        {d.plan_id ? (
                          <div style={{ display: 'flex', alignItems: 'center', gap: 4, flexWrap: 'wrap' }}>
                            <span style={{ fontSize: 11 }}>{formatHumanMachineId(d.plan_id, { kind: 'plan' })}</span>
                            <CopyableIdBadge value={d.plan_id} maxChars={12} />
                          </div>
                        ) : (
                          <span style={{ color: '#94a3b8' }}>—</span>
                        )}
                      </td>
                      <td>
                        {d.release_digest ? (
                          <CopyableIdBadge value={d.release_digest} prefix="sha256" maxChars={14} />
                        ) : (
                          <span style={{ color: '#94a3b8' }}>—</span>
                        )}
                      </td>
                      <td>
                        <div style={{ display: 'flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
                          <span className={`ck-pill ${blocked ? 'ck-pill-danger' : 'ck-pill-l2'}`}>
                            {formatHumanMachineId(d.lab_request_id, { kind: 'lab', fallback: 'Pending' })} · {d.lab_state ?? 'delivered'}
                          </span>
                          <CopyableIdBadge value={d.lab_request_id} maxChars={12} />
                        </div>
                      </td>
                      <td>
                        <div style={{ display: 'flex', gap: 5, alignItems: 'center' }}>
                          <button
                            type="button"
                            className="ck-src-btn"
                            onClick={() => onOpenArtifact('release_manifest', matchedPt)}
                          >
                            <FileText size={10} aria-hidden />
                            <span>Release</span>
                          </button>
                          <button
                            type="button"
                            className="ck-btn ck-btn-ghost"
                            style={{ padding: '3px 8px', fontSize: 10.5 }}
                            onClick={() => onNavigate('lab', 'split')}
                          >
                            Lab →
                          </button>
                        </div>
                      </td>
                    </tr>
                  );
                })
              )}
            </tbody>
          </table>
        </div>
      </div>
    </div>
  );
}
