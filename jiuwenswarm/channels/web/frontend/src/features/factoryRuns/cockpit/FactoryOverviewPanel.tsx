import type { ReactNode } from 'react';
import { FileText } from 'lucide-react';
import type { CockpitSnapshot, LiveBenchmarkPoint } from './cockpitApi';
import {
  shortSha,
  type CockpitArtifactKind,
  type CockpitLoopTab,
} from './cockpitModel';

export type FactorySubTab = 'summary' | 'intent' | 'planner' | 'scheduler';

interface FactoryOverviewPanelProps {
  snapshot: CockpitSnapshot | null;
  subTab: FactorySubTab;
  onChangeSubTab: (sub: FactorySubTab) => void;
  onNavigate: (tab: CockpitLoopTab, sub?: string) => void;
  onOpenArtifact: (kind: CockpitArtifactKind, point?: LiveBenchmarkPoint) => void;
  renderStage?: (stage: 'intent' | 'planner' | 'scheduler') => ReactNode;
}

export function FactoryOverviewPanel({
  snapshot,
  subTab,
  onChangeSubTab,
  onNavigate,
  onOpenArtifact,
  renderStage,
}: FactoryOverviewPanelProps) {
  if (subTab !== 'summary' && renderStage) {
    return (
      <div className="ck-embedded-stage" data-testid={`cockpit-factory-stage-${subTab}`}>
        {renderStage(subTab)}
      </div>
    );
  }

  const factoryLoop = snapshot?.loops.factory;
  const fKpi = snapshot?.kpi.factory;
  const latestIntent = factoryLoop?.intents?.[0] as Record<string, unknown> | undefined;
  const latestPlan = factoryLoop?.plans?.[0] as Record<string, unknown> | undefined;
  const latestRun = factoryLoop?.scheduler_runs?.[0] as Record<string, unknown> | undefined;
  const deliveries = snapshot?.deliveries ?? [];
  const series = snapshot?.live_benchmark.series ?? [];
  const tlcPct =
    typeof fKpi?.tlc_pass_rate === 'number' ? `${(fKpi.tlc_pass_rate * 100).toFixed(0)}%` : 'N/A';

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
                {fKpi?.active_intents ? `${fKpi.active_intents} RUNNING` : 'READY'}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Contract Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700 }}>
                intent.contract/2
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Total Intents</span>
              <span className="ck-mono">{String(factoryLoop?.summary?.total_intents ?? factoryLoop?.intents?.length ?? 0)}</span>
            </div>
            <div className="ck-kv-row">
              <span>Active Compiling</span>
              <span className="ck-mono">{fKpi?.active_intents ?? 0}</span>
            </div>
            <div className="ck-kv-row">
              <span>Latest Intent ID</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>
                {latestIntent?.id ? String(latestIntent.id) : '—'}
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
              Inspect Intent Stage →
            </button>
            <button
              type="button"
              className="ck-src-btn"
              style={{ padding: '6px 10px' }}
              onClick={() => onOpenArtifact('intent_contract')}
            >
              <FileText size={11} aria-hidden />
              <span>contract</span>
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
              <span className="ck-mono" style={{ fontWeight: 700 }}>
                factory.plan/1
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Total Plans</span>
              <span className="ck-mono">{String(factoryLoop?.summary?.total_plans ?? factoryLoop?.plans?.length ?? 0)}</span>
            </div>
            <div className="ck-kv-row">
              <span>Active Planning</span>
              <span className="ck-mono">{fKpi?.active_plans ?? 0}</span>
            </div>
            <div className="ck-kv-row">
              <span>Latest Plan ID</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>
                {latestPlan?.id ? String(latestPlan.id) : '—'}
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
              Inspect Planner Stage →
            </button>
            <button
              type="button"
              className="ck-src-btn"
              style={{ padding: '6px 10px' }}
              onClick={() => onOpenArtifact('plan_json')}
            >
              <FileText size={11} aria-hidden />
              <span>plan.json</span>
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
              <span className="ck-pill ck-pill-l2">{fKpi?.sealed_release_count ?? 0} SEALED</span>
            </div>
            <div className="ck-kv-row">
              <span>Release Schema</span>
              <span className="ck-mono" style={{ fontWeight: 700 }}>
                factory.release/1
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Total Scheduler Runs</span>
              <span className="ck-mono">{fKpi?.total_runs ?? 0}</span>
            </div>
            <div className="ck-kv-row">
              <span>Deliveries Handed Off</span>
              <span className="ck-mono" style={{ color: '#059669', fontWeight: 700 }}>
                {fKpi?.delivery_count ?? deliveries.length}
              </span>
            </div>
            <div className="ck-kv-row">
              <span>Latest Run ID</span>
              <span className="ck-mono" style={{ color: '#2563eb' }}>
                {latestRun?.run_id ? String(latestRun.run_id) : '—'}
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
              Inspect Scheduler Stage →
            </button>
            <button
              type="button"
              className="ck-src-btn"
              style={{ padding: '6px 10px' }}
              onClick={() => onOpenArtifact('release_manifest')}
            >
              <FileText size={11} aria-hidden />
              <span>release</span>
            </button>
          </div>
        </div>
      </div>

      {/* Planner TaskGraph Handoff Topology & Loop 1 Seam Status */}
      <div className="ck-card" data-testid="factory-topology-card">
        <div className="ck-card-title" style={{ flexWrap: 'wrap' }}>
          <span>Executable TaskGraph Handoff Topology (Intent → Planner → Scheduler → Lab Manager)</span>
          <div style={{ display: 'flex', gap: 6, alignItems: 'center', flexWrap: 'wrap' }}>
            <span className="ck-pill ck-pill-l1">deliver → Scheduler → Lab Manager</span>
            <span className="ck-pill ck-pill-bench" title="Slot 1: factory.multi_delivery_feed">
              Multi-Delivery Fan-out:{' '}
              {(snapshot?.slots.find((s) => s.id === 'factory.multi_delivery_feed')?.status === 'live' ||
                (snapshot?.kpi.ie_per_hour.multi_delivery_runs ?? 0) > 0)
                ? `LIVE (Slot 1 · ${snapshot?.kpi.ie_per_hour.multi_delivery_runs ?? 0} multi-runs)`
                : 'READY FOR PR (Slot 1)'}
            </span>
          </div>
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
            <text x="57" y="57" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">
              prepare_env
            </text>
            <text x="57" y="73" textAnchor="middle" fill="#2563eb" fontSize="8.8" fontWeight="700">
              intent.contract/2
            </text>
          </g>

          <line x1="106" y1="60" x2="142" y2="30" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />
          <line x1="106" y1="60" x2="142" y2="90" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('plan_json')}>
            <rect x="146" y="8" width="122" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
            <text x="207" y="27" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">
              build_candidate
            </text>
            <text x="207" y="43" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">
              CCv2 Capsule
            </text>
          </g>

          <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('plan_json')}>
            <rect x="146" y="68" width="122" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
            <text x="207" y="87" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">
              pack_weights
            </text>
            <text x="207" y="103" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">
              SHA-256 Manifest
            </text>
          </g>

          <line x1="268" y1="30" x2="308" y2="55" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />
          <line x1="268" y1="90" x2="308" y2="65" stroke="#2563eb" strokeWidth="1.9" markerEnd="url(#ck-pa-b)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onOpenArtifact('release_manifest')}>
            <rect x="312" y="38" width="102" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="1.8" />
            <text x="363" y="57" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">
              seal_release
            </text>
            <text x="363" y="73" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">
              factory.release/1
            </text>
          </g>

          <line x1="414" y1="60" x2="444" y2="60" stroke="#2563eb" strokeWidth="2.1" markerEnd="url(#ck-pa-b)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onChangeSubTab('scheduler')}>
            <rect x="448" y="38" width="96" height="44" rx="9" fill="#eff6ff" stroke="#2563eb" strokeWidth="2" />
            <text x="496" y="57" textAnchor="middle" fill="#1e3a8a" fontSize="10.2" fontWeight="800">
              deliver
            </text>
            <text x="496" y="73" textAnchor="middle" fill="#2563eb" fontSize="8.8" fontWeight="700">
              → Scheduler
            </text>
          </g>

          <line x1="544" y1="60" x2="574" y2="60" stroke="#059669" strokeWidth="2.1" markerEnd="url(#ck-pa-g)" />

          <g style={{ cursor: 'pointer' }} onClick={() => onNavigate('lab', 'manager')}>
            <rect x="578" y="38" width="94" height="44" rx="9" fill="#ecfdf5" stroke="#059669" strokeWidth="1.8" />
            <text x="625" y="57" textAnchor="middle" fill="#065f46" fontSize="10.2" fontWeight="800">
              Lab Manager
            </text>
            <text x="625" y="73" textAnchor="middle" fill="#059669" fontSize="8.8" fontWeight="700">
              Loop 2 Mailbox
            </text>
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
                    No sealed deliveries recorded yet. Launch a run via Intent → Planner → Scheduler to populate this ledger.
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
                      <td className="ck-mono" style={{ fontSize: 11 }}>
                        {d.intent_run_id ?? '—'}
                      </td>
                      <td className="ck-mono" style={{ fontSize: 11 }}>
                        {d.plan_id ?? '—'}
                      </td>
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
