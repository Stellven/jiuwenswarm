import { useId, useMemo } from 'react';
import { useTranslation } from 'react-i18next';
import { schedulerApi, type FinalOutputsView, type ScheduledNodeView, type ScheduledRunActivity } from './softwareFactoryApi';
import { InlineJsonEvidence } from './views/InlineJsonEvidence';

const nodeWidth = 204;
const nodeHeight = 92;
const columnGap = 56;
const rowGap = 24;
const padding = 20;

const capsuleNames: Record<string, string> = {
  'factory.source_workbench': 'Source Workbench',
  'factory.engine_inspector': 'Engine Inspector',
  'weights.build_weight_pack_compiler': 'Weight Pack Compiler',
  'factory.builder': 'Builder',
  'factory.lab_manager': 'Lab Manager',
};

function arrangeGraph(nodes: ScheduledNodeView[]) {
  const byId = new Map(nodes.map((node) => [node.node_id, node]));
  const columns: ScheduledNodeView[][] = [];
  const placed = new Set<string>();
  let pending = nodes;

  while (pending.length) {
    const ready = pending.filter((node) => node.depends_on.every((id) => !byId.has(id) || placed.has(id)));
    // The server validates the DAG. Preserve node access if a legacy snapshot contains a cycle.
    if (!ready.length) {
      columns.push(pending);
      break;
    }
    columns.push(ready);
    ready.forEach((node) => placed.add(node.node_id));
    pending = pending.filter((node) => !placed.has(node.node_id));
  }

  const height = 2 * padding + Math.max(...columns.map((c) => c.length)) * (nodeHeight + rowGap) - rowGap;
  const width = 2 * padding + columns.length * (nodeWidth + columnGap) - columnGap;
  const positions = new Map(columns.flatMap((column, index) => {
    const top = (height - column.length * (nodeHeight + rowGap) + rowGap) / 2;
    return column.map((node, row) => [node.node_id, {
      x: padding + index * (nodeWidth + columnGap),
      y: top + row * (nodeHeight + rowGap),
    }] as const);
  }));
  return { height, width, positions };
}

export function ScheduledTaskGraph({ runId, nodes, selectedId, activity, output, onSelect }: {
  runId: string;
  nodes: ScheduledNodeView[];
  selectedId: string;
  activity?: ScheduledRunActivity;
  output?: FinalOutputsView | null;
  onSelect: (id: string) => void;
}) {
  const { t } = useTranslation();
  const arrowId = useId();
  const { height, width, positions } = useMemo(() => arrangeGraph(nodes), [nodes]);

  const completed = new Set(nodes.filter((node) => node.state === 'done').map((node) => node.node_id));

  const k = 'softwareFactory.scheduler.taskGraph';
  const builtImage = output?.release?.image || nodes.some((node) => {
    const outputs = (node.final ?? node.preliminary)?.outputs;
    return node.kind === 'build' && Array.isArray(outputs) &&
      outputs.some((item) => typeof item === 'object' && item?.kind === 'image');
  });
  const requests = new Set([output?.lab_reference?.request_id, output?.lab_delivery?.request_id].filter(Boolean));
  const actual = new Map<string, Set<string>>();
  for (const event of activity?.events ?? []) {
    if (!event.node_id) continue;
    if (['lab_request', 'lab_reference_report'].includes(event.kind) && event.subject) requests.add(event.subject);
    if (event.kind !== 'cc_call' || !['succeeded', 'recorded', 'success'].includes(event.state ?? '')) continue;
    const capsule = event.label.slice(0, event.label.lastIndexOf('.'));
    if (!capsule || ['factory.evidence', 'factory.node_check', 'factory.scheduler'].includes(capsule)) continue;
    const names = actual.get(event.node_id) ?? new Set<string>();
    names.add(capsuleNames[capsule] ?? capsule);
    actual.set(event.node_id, names);
  }

  if (!nodes.length) return null;

  return (
    <section className="sf-card" data-testid="sf-scheduler-taskgraph">
      <div className="sf-run-activity-header">
        <h3 className="sf-taskgraph-title">{t('softwareFactory.scheduler.taskGraph.title')}</h3>

      </div>
      <p className="sf-taskgraph-counts" data-testid="sf-taskgraph-counts">
        {t(`${k}.nodeCounts`, { done: completed.size, total: nodes.length })} ·
        {' '}{t(`${k}.labRequestCount`, { count: requests.size })}
      </p>
      <div className="sf-taskgraph-scroll" role="region" tabIndex={0}
        aria-label={t('softwareFactory.scheduler.taskGraph.dependencies')}>
        <div className="sf-taskgraph-canvas" style={{ width, height }}>
          <svg width={width} height={height} className="sf-taskgraph-edges" aria-hidden="true">
            <defs>
              <marker id={arrowId} viewBox="0 0 9 10" refX="8" refY="5"
                markerWidth="8" markerHeight="9" orient="auto" markerUnits="userSpaceOnUse">
                <path d="M 0 0 L 9 5 L 0 10 z" fill="currentColor" />
              </marker>
            </defs>
            {nodes.flatMap((node) => node.depends_on.map((dependency, index) => {
              const from = positions.get(dependency);
              const to = positions.get(node.node_id);
              if (!from || !to) return null;
              const x1 = from.x + nodeWidth;
              const y1 = from.y + nodeHeight / 2;
              const incomingOffset = (index + 1) * (nodeHeight - 20) / (node.depends_on.length + 1);
              const y2 = to.y + 10 + incomingOffset;
              const x2 = to.x - 3;
              const lead = columnGap / 2;
              const d = to.x - x1 > columnGap
                ? `M ${x1} ${y1} H ${x1 + lead} V 10 H ${x2 - lead} V ${y2} H ${x2}`
                : `M ${x1} ${y1} C ${x1 + lead} ${y1}, ${x2 - lead} ${y2}, ${x2} ${y2}`;
              return <path key={JSON.stringify([dependency, node.node_id])}
                data-testid="sf-taskgraph-edge" d={d} fill="none" stroke="currentColor"
                strokeWidth="1.6" markerEnd={`url(#${arrowId})`} />;
            }))}
          </svg>
          {nodes.map((node) => {
            const { x, y } = positions.get(node.node_id)!;
            const planned = node.depends_on.some((id) => !completed.has(id)) ? 'dependencies'
              : node.finalized ? 'finalized' : 'pending';
            const state = node.hold ? 'held' : !node.state || node.state === 'proposed' ? planned : node.state;
            const terminal = node.kind === 'deliver' && !nodes.some((other) => other.depends_on.includes(node.node_id));
            const label = builtImage && terminal ? t(`${k}.deliverImage`)
              : node.title && node.title.length <= 34 ? node.title : node.node_id.replace(/[_-]/g, ' ');
            const used = [...(actual.get(node.node_id) ?? [])].join(', ');
            const statusClass = state === 'done' ? 'is-good' : state === 'failed' || state === 'blocked'
              ? 'is-bad' : state === 'held' ? 'is-warn' : state === 'running' || state === 'ready' ? 'is-info' : '';
            return (
              <button key={node.node_id} type="button" className="sf-taskgraph-node"
                data-testid={`sf-taskgraph-node-${node.node_id}`}
                style={{ left: x, top: y, width: nodeWidth, height: nodeHeight }}
                aria-pressed={selectedId === node.node_id}
                aria-description={t('softwareFactory.scheduler.taskGraph.dependsOn', {
                  nodes: node.depends_on.join(', ') || t('softwareFactory.scheduler.taskGraph.none'),
                })}
                onClick={() => onSelect(node.node_id)}>
                <span className="sf-taskgraph-node-label" title={node.title || node.node_id}>
                  {label}
                </span>
                <span className={`planner-badge ${statusClass}`}>
                  {terminal && output?.lab_delivery
                    ? t(`softwareFactory.scheduler.finalDeliverables.labStates.${output.lab_delivery.state}`, {
                      defaultValue: output.lab_delivery.state,
                    })
                    : t(`${k}.states.${state}`, { defaultValue: state })}
                </span>
                {used && <small className="sf-taskgraph-used" title={used} data-testid="sf-taskgraph-used-ccs">{used}</small>}
              </button>
            );
          })}
        </div>
      </div>
      <InlineJsonEvidence key={runId} label={t('softwareFactory.taskView.viewPlan')}
        load={() => schedulerApi.inputPlan(runId)} testId="sf-input-plan" />
    </section>
  );
}
