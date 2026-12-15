import { useState, type ReactNode } from 'react';
import { FileText, Play } from 'lucide-react';
import type { CockpitLineage, CockpitSnapshot, LiveBenchmarkPoint } from './cockpitApi';
import {
  resolveActiveHardwareProfile,
  shortSha,
  type CockpitArtifactKind,
  type CockpitLoopTab,
} from './cockpitModel';
import { CdrWaveIntakeCard } from './CdrWaveIntakeCard';
import { PlannerDemoPlayer } from './PlannerDemoPlayer';

export type FactorySubTab = 'summary' | 'intent' | 'planner' | 'scheduler';

interface FactoryOverviewPanelProps {
  snapshot: CockpitSnapshot | null;
  selectedPoint?: LiveBenchmarkPoint | null;
  selectedLineage?: CockpitLineage | null;
  subTab: FactorySubTab;
  onChangeSubTab: (sub: FactorySubTab) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  renderStage?: (stage: 'intent' | 'planner' | 'scheduler') => ReactNode;
}

export function FactoryOverviewPanel({
  snapshot,
  selectedPoint,
  selectedLineage,
  subTab,
  onChangeSubTab,
  onNavigate,
  onOpenArtifact,
  renderStage,
}: FactoryOverviewPanelProps) {
  const [classicStage, setClassicStage] = useState<'intent' | 'planner' | 'scheduler' | null>(null);
  const [showPlannerDemo, setShowPlannerDemo] = useState<boolean>(false);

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
  const latestIntent = intents[0];
  const latestPlan = plans[0];
  const latestRun = schedRuns[0];
  const deliveries = snapshot?.deliveries ?? [];
  const series = snapshot?.live_benchmark.series ?? [];
  const tlcPct =
    typeof fKpi?.tlc_pass_rate === 'number' ? `${(fKpi.tlc_pass_rate * 100).toFixed(0)}%` : 'N/A';

  const activeIntentId =
    selectedLineage?.intent_run_id ??
    selectedPoint?.intent_run_id ??
    (latestIntent?.id ? String(latestIntent.id) : 'contract-from-cli');
  const activePlanId =
    selectedLineage?.plan_id ??
    selectedPoint?.plan_id ??
    (latestPlan?.id ? String(latestPlan.id) : '—');
  const activeRunId =
    selectedLineage?.scheduler_run_id ??
    selectedPoint?.run_id ??
    (latestRun?.run_id ? String(latestRun.run_id) : '—');
  const activeTaskId =
    selectedLineage?.task_id ??
    selectedPoint?.task_id ??
    (latestRun?.task_id ? String(latestRun.task_id) : 'mimo-mxfp4-dgx-spark');
  const activeReleaseDigest =
    selectedPoint?.release_digest ??
    selectedLineage?.deliveries?.[0]?.release_digest ??
    deliveries.find((d) => d.release_digest)?.release_digest ??
    null;
  const activeLabReqId =
    selectedPoint?.lab_request_id ??
    selectedLineage?.deliveries?.[0]?.lab_request_id ??
    deliveries.find((d) => d.lab_request_id)?.lab_request_id ??
    'pending';
  const activeGenLabel = selectedPoint?.generation_label ?? 'LIVE';
  const runningSchedulers = schedRuns.filter((r) => String(r.state ?? '').toLowerCase() === 'running');
  const activeProfile = resolveActiveHardwareProfile(snapshot).profile;

  // ==================== SUB-TAB 1: INTENT ====================
  if (subTab === 'intent') {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-factory-intent">
        <CdrWaveIntakeCard
          cdrWaves={snapshot?.cdr_waves}
          continuousRuns={snapshot?.continuous_runs}
          defaultProfile={activeProfile.id}
        />
        <div className="ck-grid-2">
          <div className="ck-card" style={{ borderTop: '3px solid #2563eb' }}>
            <div className="ck-card-title">
              <span>1. Intent Compiler — Active Contract</span>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <span className="ck-pill ck-pill-l1">
                  {fKpi?.active_intents ? `${fKpi.active_intents} COMPILING` : 'Ready for planning'}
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
              <span>Active Intent / Contract ID</span>
              <span className="ck-mono" style={{ fontWeight: 700, color: '#2563eb' }}>
                {activeIntentId}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Task Scope</span>
              <span className="ck-mono">{activeTaskId}</span>
            </div>
            <div className="ck-kv-row">
              <span>Contract Schema</span>
              <span className="ck-mono">intent.contract/2 · Studio live root</span>
            </div>
            <div className="ck-kv-row">
              <span>Target Machine Profile</span>
              <span className="ck-mono">
                {activeProfile.id} · {activeProfile.modelLabel.split(' ')[0]} · {activeProfile.peakBandwidthGBs} GB/s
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

            <div style={{ marginTop: 12 }}>
              <div style={{ fontSize: 11.5, fontWeight: 750, marginBottom: 6, color: '#0f172a' }}>
                Workspace Resources &amp; Evidence Specs
              </div>
              <table className="ck-table">
                <thead>
                  <tr>
                    <th>Resource</th>
                    <th>Role</th>
                    <th>Scope</th>
                    <th>Inspect</th>
                  </tr>
                </thead>
                <tbody>
                  <tr>
                    <td className="ck-mono" style={{ fontWeight: 700 }}>
                      {activeProfile.id === 'bluezone-sm89' ? 'bluezone-sm89-target-spec.md' : 'spark-target-spec.md'}
                    </td>
                    <td><span className="ck-pill ck-pill-muted">benchmark_spec</span></td>
                    <td>{activeProfile.shortName} Roofline</td>
                    <td>
                      <button type="button" className="ck-src-btn" onClick={() => onOpenArtifact('intent_spec')}>
                        <FileText size={10} aria-hidden />
                        <span>Open</span>
                      </button>
                    </td>
                  </tr>
                  <tr>
                    <td className="ck-mono" style={{ fontWeight: 700 }}>intent.contract.yaml</td>
                    <td><span className="ck-pill ck-pill-l1">intent.contract/2</span></td>
                    <td>{activeTaskId}</td>
                    <td>
                      <button type="button" className="ck-src-btn" onClick={() => onOpenArtifact('intent_contract')}>
                        <FileText size={10} aria-hidden />
                        <span>Open</span>
                      </button>
                    </td>
                  </tr>
                  <tr>
                    <td className="ck-mono" style={{ fontWeight: 700 }}>graph.json</td>
                    <td><span className="ck-pill ck-pill-l2">planner_handoff</span></td>
                    <td>{activePlanId}</td>
                    <td>
                      <button type="button" className="ck-src-btn" onClick={() => onOpenArtifact('plan_json')}>
                        <FileText size={10} aria-hidden />
                        <span>Open</span>
                      </button>
                    </td>
                  </tr>
                </tbody>
              </table>
            </div>
          </div>

          <div className="ck-card">
            <div className="ck-card-title">
              <span>Frozen Contract Specification (intent.contract/2)</span>
              <button
                type="button"
                className="ck-src-btn"
                onClick={() => onOpenArtifact('intent_contract')}
              >
                <FileText size={10} aria-hidden />
                <span>Open intent.contract.yaml</span>
              </button>
            </div>
            <pre className="ck-code-block">{activeProfile.id === 'bluezone-sm89' ? `schema: intent.contract/2
contract:
  id: ${activeTaskId}
  intent_run_id: ${activeIntentId}
  state: frozen
objective:
  kind: improve_inference_engine
  request: "Maximize fresh decode throughput on bluezone-sm89 (Granite-4.0-H-Tiny)"
subject:
  machine: { profile: bluezone-sm89, gpu: "2x RTX 4080 SUPER (sm_89)", peak_bw_gbs: 736 }
  model: { id: Granite-4.0-H-Tiny, quants: [Q4_K_M, Q2_K] }
measurement:
  arms:
    - { id: reference, is: gpu_stock_pinned }
    - { id: candidate, is: "C×D×R wave" }
  observed:
    - fresh_decode_mean
    - fresh_ttft_mean_ms
    - vram_peak_mib
    - stage1_ok
    - parity_vs_quant_stock
guards:
  max_vram_peak_mib: 16376
  ttft_regression_pct_max: 5.0
  parity: required` : `schema: intent.contract/2
contract:
  id: ${activeTaskId}
  intent_run_id: ${activeIntentId}
  state: frozen
objective:
  kind: improve_inference_engine
  request: "Maximize holistic Roofline score on single DGX Spark GB10"
subject:
  machine: { profile: spark-gb10, arch: aarch64, target_id: tpc-spark-001 }
measurement:
  arms:
    - { id: reference, is: stock_pinned }
    - { id: candidate, is: "${activeGenLabel}" }
  observed:
    - decode_tokens_per_second
    - client_ttft_ms
    - cgroup_peak_memory_bytes
    - bit_exact_parity
    - p99_tail_latency_ms
guards:
  max_peak_memory_gib: 108.0
  swap_bytes: 0
  parity_when_disabled: bit_exact`}</pre>
          </div>
        </div>
      </div>
    );
  }

  // ==================== SUB-TAB 2: PLANNER ====================
  if (subTab === 'planner') {
    return (
      <div style={{ display: 'flex', flexDirection: 'column', gap: 12 }} data-testid="cockpit-factory-planner">
        {showPlannerDemo && (
          <PlannerDemoPlayer
            activeProfile={activeProfile}
            activeIntentId={activeIntentId}
            activePlanId={activePlanId}
            onClose={() => setShowPlannerDemo(false)}
          />
        )}
        <div className="ck-grid-2">
          <div className="ck-card" style={{ borderTop: '3px solid #2563eb' }}>
            <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 6 }}>
              <span>2. Planner — Formal TaskGraph Verification</span>
              <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
                <button
                  type="button"
                  className="ck-btn ck-btn-l1"
                  style={{ padding: '3px 9px', fontSize: 10.5 }}
                  onClick={() => setShowPlannerDemo((prev) => !prev)}
                  data-testid="planner-orchestration-play-btn"
                >
                  <Play size={10} aria-hidden />
                  <span>{showPlannerDemo ? 'Hide Synthesis' : 'Play Orchestration'}</span>
                </button>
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
              <span>Active Plan ID &amp; Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700, color: '#2563eb' }}>
                {activePlanId} · factory.plan/1
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Total Compiled Plans</span>
              <span className="ck-mono">
                {String(factoryLoop?.summary?.total_plans ?? plans.length)} stored · {fKpi?.active_plans ?? 0} active
              </span>
            </div>
            <div className="ck-kv-row">
              <span>TLC Model Checker</span>
              <span style={{ color: '#059669', fontWeight: 750 }}>2-Pass Safety + Delivery Verification</span>
            </div>
            <div className="ck-kv-row">
              <span>Handoff Target</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>deliver → Scheduler ({activeRunId})</span>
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

          <div className="ck-card">
            <div className="ck-card-title">
              <span>Executable TaskGraph Topology (Click Any Node)</span>
              <span className="ck-pill ck-pill-l1">build_candidate → deliver</span>
            </div>
            <svg viewBox="0 0 560 155" width="100%" xmlns="http://www.w3.org/2000/svg">
              <defs>
                <marker id="ck-pl-pa" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                  <path d="M0 1 L10 5 L0 9 z" fill="#2563eb" />
                </marker>
              </defs>
              <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('intent_contract')}>
                <rect x="10" y="52" width="98" height="46" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
                <text x="59" y="72" textAnchor="middle" fill="#1e3a8a" fontSize="10.5" fontWeight="800">prepare_env</text>
                <text x="59" y="88" textAnchor="middle" fill="#059669" fontSize="9.2" fontWeight="700">DONE ✓</text>
              </g>
              <line x1="108" y1="75" x2="144" y2="42" stroke="#2563eb" strokeWidth="2" markerEnd="url(#ck-pl-pa)" />
              <line x1="108" y1="75" x2="144" y2="108" stroke="#2563eb" strokeWidth="2" markerEnd="url(#ck-pl-pa)" />
              <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('plan_json')}>
                <rect x="148" y="16" width="124" height="46" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
                <text x="210" y="36" textAnchor="middle" fill="#1e3a8a" fontSize="10.5" fontWeight="800">build_candidate</text>
                <text x="210" y="52" textAnchor="middle" fill="#059669" fontSize="9.2" fontWeight="700">CCv2 · VERIFIED ✓</text>
              </g>
              <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('plan_json')}>
                <rect x="148" y="86" width="124" height="46" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
                <text x="210" y="106" textAnchor="middle" fill="#1e3a8a" fontSize="10.5" fontWeight="800">pack_weights</text>
                <text x="210" y="122" textAnchor="middle" fill="#059669" fontSize="9.2" fontWeight="700">SHA-256 · BOUND ✓</text>
              </g>
              <line x1="272" y1="39" x2="314" y2="70" stroke="#2563eb" strokeWidth="2" markerEnd="url(#ck-pl-pa)" />
              <line x1="272" y1="109" x2="314" y2="80" stroke="#2563eb" strokeWidth="2" markerEnd="url(#ck-pl-pa)" />
              <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('release_manifest')}>
                <rect x="318" y="52" width="104" height="46" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
                <text x="370" y="72" textAnchor="middle" fill="#1e3a8a" fontSize="10.5" fontWeight="800">seal_release</text>
                <text x="370" y="88" textAnchor="middle" fill="#059669" fontSize="9.2" fontWeight="700">SEALED ✓</text>
              </g>
              <line x1="422" y1="75" x2="452" y2="75" stroke="#2563eb" strokeWidth="2.4" markerEnd="url(#ck-pl-pa)" />
              <g style={{ cursor: 'pointer' }} onClick={() => onChangeSubTab('scheduler')}>
                <rect x="456" y="52" width="96" height="46" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="2" />
                <text x="504" y="72" textAnchor="middle" fill="#1e3a8a" fontSize="10.5" fontWeight="800">deliver</text>
                <text x="504" y="88" textAnchor="middle" fill="#2563eb" fontSize="9.2" fontWeight="700">→ Scheduler</text>
              </g>
            </svg>
          </div>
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
                  <th>Plan ID</th>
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
                    return (
                      <tr key={pid}>
                        <td className="ck-mono" style={{ fontWeight: 700, color: '#1d4ed8' }}>{pid}</td>
                        <td>
                          <span className={`ck-pill ${ok ? 'ck-pill-l2' : st === 'running' ? 'ck-pill-amber' : 'ck-pill-muted'}`}>
                            {st}
                          </span>
                        </td>
                        <td className="ck-mono" style={{ fontSize: 11, color: '#475569' }}>
                          {String(pl.requirements_id ?? pl.intent_run_id ?? '—')}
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
              <span className="ck-mono" style={{ fontWeight: 700, color: '#2563eb' }}>
                {activeRunId}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Task ID</span>
              <span className="ck-mono">{activeTaskId}</span>
            </div>
            <div className="ck-kv-row">
              <span>Total Monitored Scheduler Runs</span>
              <span className="ck-mono">
                {schedRuns.length} tracked · {runningSchedulers.length} active right now
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Sealed Release Artifact</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>
                {shortSha(activeReleaseDigest, 22)}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Lab Handoff Target</span>
              <span className="ck-mono" style={{ color: '#059669' }}>
                {activeLabReqId} (via Lab Manager :19220)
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
              <span>Active &amp; Recent Scheduler Runs (Live Bluezone Stores)</span>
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
                      return (
                        <tr key={rid} className={isLive ? 'winner-row' : ''}>
                          <td>
                            <strong style={{ fontSize: 11.5 }}>{tid}</strong>
                            <div className="ck-mono" style={{ fontSize: 10, color: '#64748b' }}>
                              {sr.evidence_cursor !== undefined ? `cursor ${String(sr.evidence_cursor)} · rev ${String(sr.revision ?? 0)}` : rid}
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
                            {String(sr.target ?? 'spark-gb10')}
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
      {/* Equal 3-Column Tier-2 Component Summary: Intent · Planner · Scheduler */}
      <div className="ck-grid-3">
        {/* 1. Intent */}
        <div
          className="ck-card"
          style={{ borderTop: '3px solid #2563eb', display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}
        >
          <div>
            <div className="ck-card-title">
              <span>1. Intent (Contract Compiler)</span>
              <span className="ck-pill ck-pill-l1">
                {fKpi?.active_intents ? `${fKpi.active_intents} RUNNING` : 'SEALED'}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Contract Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700 }}>intent.contract/2</span>
            </div>
            <div className="ck-kv-row">
              <span>Target Hardware</span>
              <span className="ck-mono">{activeProfile.id} · {activeProfile.modelLabel.split(' ')[0]}</span>
            </div>
            <div className="ck-kv-row">
              <span>Hard Guards</span>
              <span className="ck-mono" style={{ color: '#059669' }}>{activeProfile.memoryGuardLabel}</span>
            </div>
            <div className="ck-kv-row">
              <span>Active Intent</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>{activeIntentId}</span>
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

        {/* 2. Planner */}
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
              <span>Plan Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700 }}>factory.plan/1</span>
            </div>
            <div className="ck-kv-row">
              <span>Total Plans</span>
              <span className="ck-mono">{String(factoryLoop?.summary?.total_plans ?? plans.length)}</span>
            </div>
            <div className="ck-kv-row">
              <span>Active Planning</span>
              <span className="ck-mono">{fKpi?.active_plans ?? 0}</span>
            </div>
            <div className="ck-kv-row">
              <span>Latest Plan ID</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>{activePlanId}</span>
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
              className="ck-btn ck-btn-l1"
              style={{ padding: '6px 10px', fontSize: 11 }}
              onClick={() => {
                setShowPlannerDemo(true);
                onChangeSubTab('planner');
              }}
              data-testid="summary-planner-play-btn"
            >
              <Play size={10} aria-hidden />
              <span>Play</span>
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

        {/* 3. Scheduler */}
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
              <span>Latest Run ID</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>{activeRunId}</span>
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

      {/* Planner TaskGraph Handoff Topology */}
      <div className="ck-card" data-testid="factory-topology-card">
        <div className="ck-card-title" style={{ flexWrap: 'wrap' }}>
          <span>Executable TaskGraph Handoff Topology (Intent → Planner → Scheduler → Lab Manager)</span>
          <span className="ck-pill ck-pill-l1">deliver → Scheduler → Lab Manager</span>
        </div>

        <svg viewBox="0 0 680 122" width="100%" style={{ maxHeight: 132 }} xmlns="http://www.w3.org/2000/svg">
          <defs>
            <marker id="ck-pa-b" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M0 1 L10 5 L0 9 z" fill="#2563eb" />
            </marker>
            <marker id="ck-pa-g" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
              <path d="M0 1 L10 5 L0 9 z" fill="#059669" />
            </marker>
          </defs>

          <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('intent_contract')}>
            <rect x="8" y="38" width="98" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
            <text x="57" y="57" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">prepare_env</text>
            <text x="57" y="73" textAnchor="middle" fill="#2563eb" fontSize="8.8" fontWeight="700">intent.contract/2</text>
          </g>

          <line x1="106" y1="60" x2="142" y2="30" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />
          <line x1="106" y1="60" x2="142" y2="90" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('plan_json')}>
            <rect x="146" y="8" width="122" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
            <text x="207" y="27" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">build_candidate</text>
            <text x="207" y="43" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">CCv2 Capsule</text>
          </g>

          <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('plan_json')}>
            <rect x="146" y="68" width="122" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
            <text x="207" y="87" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">pack_weights</text>
            <text x="207" y="103" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">SHA-256 Manifest</text>
          </g>

          <line x1="268" y1="30" x2="308" y2="55" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />
          <line x1="268" y1="90" x2="308" y2="65" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('release_manifest')}>
            <rect x="312" y="38" width="102" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
            <text x="363" y="57" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">seal_release</text>
            <text x="363" y="73" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">factory.release/1</text>
          </g>

          <line x1="414" y1="60" x2="444" y2="60" stroke="#2563eb" strokeWidth="2.1" markerEnd="url(#ck-pa-b)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onChangeSubTab('scheduler')}>
            <rect x="448" y="38" width="96" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="2" />
            <text x="496" y="57" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">deliver</text>
            <text x="496" y="73" textAnchor="middle" fill="#2563eb" fontSize="8.8" fontWeight="700">→ Scheduler</text>
          </g>

          <line x1="544" y1="60" x2="574" y2="60" stroke="#059669" strokeWidth="2.1" markerEnd="url(#ck-pa-g)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onNavigate('lab', 'manager')}>
            <rect x="578" y="38" width="94" height="44" rx="9" fill="#ecfdf5" stroke="#059669" strokeWidth="1.8" />
            <text x="625" y="57" textAnchor="middle" fill="#065f46" fontSize="10.2" fontWeight="800">Lab Manager</text>
            <text x="625" y="73" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">Loop 2 Mailbox</text>
          </g>
        </svg>
      </div>

      {/* Sealed Deliveries Ledger -> Handed Off to Loop 2 Lab */}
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
                  return (
                    <tr key={d.delivery_id} className={d.winner ? 'winner-row' : blocked ? 'blocked-row' : ''}>
                      <td>
                        <strong>{d.node_id}</strong> ·{' '}
                        <span className="ck-mono" style={{ fontSize: 11, color: '#64748b' }}>
                          {d.task_id ?? d.run_id ?? d.delivery_id}
                        </span>
                      </td>
                      <td className="ck-mono" style={{ fontSize: 11 }}>{d.intent_run_id ?? '—'}</td>
                      <td className="ck-mono" style={{ fontSize: 11 }}>{d.plan_id ?? '—'}</td>
                      <td className="ck-mono" style={{ fontSize: 11, color: '#2563eb' }}>
                        {shortSha(d.release_digest, 16)}
                      </td>
                      <td>
                        <span className={`ck-pill ${blocked ? 'ck-pill-danger' : 'ck-pill-l2'}`}>
                          {d.lab_request_id ?? 'pending'} · {d.lab_state ?? 'delivered'}
                        </span>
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
