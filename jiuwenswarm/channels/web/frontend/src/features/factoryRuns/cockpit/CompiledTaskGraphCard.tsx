import { useMemo, useState } from 'react';
import { FileText, GitBranch } from 'lucide-react';
import type { ActiveTaskGraphPayload, CompiledTaskGraphNode } from './cockpitApi';
import { formatHumanMachineId, layoutTaskGraphNodes, type CockpitArtifactKind } from './cockpitModel';
import { CopyableIdBadge } from './CopyableIdBadge';

interface CompiledTaskGraphCardProps {
  activeGraph?: ActiveTaskGraphPayload | null;
  modelName?: string | null;
  title?: string;
  compact?: boolean;
  onOpenArtifact: (kind: CockpitArtifactKind) => void;
  onNavigateScheduler?: () => void;
}

function nodeColors(node: CompiledTaskGraphNode): { fill: string; stroke: string; text: string; badge: string } {
  const kind = node.kind.toLowerCase();
  const state = node.state.toLowerCase();
  if (state === 'failed' || state === 'blocked') {
    return { fill: '#fef2f2', stroke: '#dc2626', text: '#991b1b', badge: '#dc2626' };
  }
  if (kind === 'deliver' || node.node_id.startsWith('deliver') || state === 'done' || state === 'succeeded') {
    return { fill: '#ecfdf5', stroke: '#059669', text: '#065f46', badge: '#059669' };
  }
  if (kind === 'integrate' || kind === 'build' || kind === 'implement') {
    return { fill: '#eff6ff', stroke: '#2563eb', text: '#1e3a8a', badge: '#2563eb' };
  }
  return { fill: '#f8fafc', stroke: '#64748b', text: '#0f172a', badge: '#475569' };
}

function truncateSvgLabel(text: string, maxLen: number): string {
  return text.length > maxLen ? `${text.slice(0, maxLen - 1)}…` : text;
}

export function CompiledTaskGraphCard({
  activeGraph,
  modelName,
  title = 'Compiled TaskGraph Topology',
  compact = false,
  onOpenArtifact,
  onNavigateScheduler,
}: CompiledTaskGraphCardProps) {
  const [selectedNodeId, setSelectedNodeId] = useState<string | null>(null);
  const layout = useMemo(() => layoutTaskGraphNodes(activeGraph), [activeGraph]);
  const selectedNode = useMemo(
    () => activeGraph?.nodes.find((n) => n.node_id === selectedNodeId) ?? null,
    [activeGraph?.nodes, selectedNodeId],
  );

  const hasNodes = Boolean(activeGraph && layout.nodes.length > 0);
  const planTitle = activeGraph
    ? formatHumanMachineId(activeGraph.task_id || activeGraph.plan_id, {
        model: modelName,
        kind: 'plan',
        fallback: 'Compiled Plan',
      })
    : null;

  return (
    <div className="ck-card" data-testid="factory-topology-card">
      <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 6 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
          <span>{title}</span>
          {planTitle && (
            <span className="ck-pill ck-pill-l1" style={{ fontSize: 10 }}>
              {planTitle}
            </span>
          )}
          {activeGraph?.plan_id && <CopyableIdBadge value={activeGraph.plan_id} maxChars={16} />}
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
          {hasNodes ? (
            <>
              <span className="ck-pill ck-pill-l2" data-testid="factory-runs-planner-topology-live">
                ● LIVE · {activeGraph!.node_count} nodes ({activeGraph!.source})
              </span>
              {activeGraph!.tlc_verified === true && (
                <span className="ck-pill ck-pill-l2">TLC Verified</span>
              )}
              <button
                type="button"
                className="ck-src-btn"
                onClick={() => onOpenArtifact('plan_json')}
              >
                <FileText size={10} aria-hidden />
                <span>graph.json</span>
              </button>
            </>
          ) : (
            <span className="ck-pill ck-pill-muted" data-testid="factory-runs-planner-topology-empty">
              NO COMPILED GRAPH
            </span>
          )}
        </div>
      </div>

      {!hasNodes ? (
        <div
          data-testid="factory-runs-planner-topology-empty-body"
          style={{
            padding: compact ? '18px 14px' : '24px 16px',
            borderRadius: 8,
            border: '1px dashed #cbd5e1',
            background: '#f8fafc',
            textAlign: 'center',
            color: '#475569',
          }}
        >
          <div style={{ display: 'inline-flex', alignItems: 'center', gap: 6, fontSize: 12.5, fontWeight: 700, color: '#0f172a' }}>
            <GitBranch size={14} aria-hidden />
            <span>No compiled TaskGraph for this wave yet</span>
          </div>
          <div style={{ fontSize: 11.2, color: '#64748b', marginTop: 4 }}>
            Launch a wave or compile a plan to render its verified <code className="ck-mono">graph.json</code> nodes and dependency edges here.
          </div>
        </div>
      ) : (
        <>
          <div style={{ overflowX: 'auto', width: '100%' }}>
            <svg
              viewBox={`0 0 ${layout.width} ${layout.height}`}
              width="100%"
              style={{ minWidth: Math.min(layout.width, 520), maxHeight: compact ? 220 : 320, display: 'block' }}
              xmlns="http://www.w3.org/2000/svg"
              data-testid="factory-runs-compiled-taskgraph-svg"
            >
              <defs>
                <marker id="ck-real-dag-arrow" viewBox="0 0 10 10" refX="7" refY="5" markerWidth="6" markerHeight="6" orient="auto">
                  <path d="M0 1 L10 5 L0 9 z" fill="#2563eb" />
                </marker>
              </defs>

              {layout.edges.map((edge) => {
                const midX = Math.round((edge.x1 + edge.x2) / 2);
                return (
                  <path
                    key={`${edge.fromId}->${edge.toId}`}
                    d={`M ${edge.x1} ${edge.y1} C ${midX} ${edge.y1}, ${midX} ${edge.y2}, ${edge.x2} ${edge.y2}`}
                    fill="none"
                    stroke="#93c5fd"
                    strokeWidth="1.8"
                    markerEnd="url(#ck-real-dag-arrow)"
                  />
                );
              })}

              {layout.nodes.map(({ node, x, y, width, height }) => {
                const colors = nodeColors(node);
                const isSelected = selectedNode?.node_id === node.node_id;
                return (
                  <g
                    key={node.node_id}
                    style={{ cursor: 'pointer' }}
                    onClick={() => setSelectedNodeId((prev) => (prev === node.node_id ? null : node.node_id))}
                    data-testid={`taskgraph-node-${node.node_id}`}
                  >
                    <title>{`${node.node_id} (${node.kind} · ${node.state}): ${node.title}`}</title>
                    <rect
                      x={x}
                      y={y}
                      width={width}
                      height={height}
                      rx={9}
                      fill={colors.fill}
                      stroke={isSelected ? '#1d4ed8' : colors.stroke}
                      strokeWidth={isSelected ? 2.6 : 1.6}
                    />
                    <text
                      x={x + width / 2}
                      y={y + 22}
                      textAnchor="middle"
                      fill={colors.text}
                      fontSize="10.2"
                      fontWeight="800"
                    >
                      {truncateSvgLabel(node.node_id, 20)}
                    </text>
                    <text
                      x={x + width / 2}
                      y={y + 39}
                      textAnchor="middle"
                      fill={colors.badge}
                      fontSize="8.8"
                      fontWeight="700"
                    >
                      {truncateSvgLabel(`${node.kind} · ${node.state}`, 22)}
                    </text>
                  </g>
                );
              })}
            </svg>
          </div>

          {selectedNode && (
            <div
              data-testid="taskgraph-node-inspector"
              style={{
                marginTop: 8,
                padding: '8px 10px',
                borderRadius: 8,
                background: '#f8fafc',
                border: '1px solid #cbd5e1',
                fontSize: 11.2,
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                gap: 10,
                flexWrap: 'wrap',
              }}
            >
              <div style={{ minWidth: 0 }}>
                <strong className="ck-mono" style={{ color: '#0f172a' }}>{selectedNode.node_id}</strong>{' '}
                <span className="ck-pill ck-pill-muted" style={{ fontSize: 9.5 }}>{selectedNode.kind}</span>{' '}
                <span className="ck-pill ck-pill-l1" style={{ fontSize: 9.5 }}>{selectedNode.state}</span>
                <div style={{ color: '#475569', marginTop: 3 }}>{selectedNode.title}</div>
                {selectedNode.depends_on.length > 0 && (
                  <div className="ck-mono" style={{ fontSize: 10, color: '#64748b', marginTop: 2 }}>
                    depends_on: {selectedNode.depends_on.join(', ')}
                  </div>
                )}
              </div>
              <div style={{ display: 'flex', gap: 6 }}>
                <button type="button" className="ck-src-btn" onClick={() => onOpenArtifact('plan_json')}>
                  <FileText size={10} aria-hidden />
                  <span>Inspect graph.json</span>
                </button>
                {onNavigateScheduler && selectedNode.kind === 'deliver' && (
                  <button type="button" className="ck-btn ck-btn-ghost" style={{ padding: '3px 8px', fontSize: 10.5 }} onClick={onNavigateScheduler}>
                    Scheduler →
                  </button>
                )}
              </div>
            </div>
          )}
        </>
      )}
    </div>
  );
}
