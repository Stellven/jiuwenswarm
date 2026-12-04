import {
  capsuleHref,
  nodeHref,
  readFactoryEntry as readLegacyFactoryEntry,
  recordHref,
  runFilesHref,
  runHref,
  type FactoryEntry as LegacyFactoryEntry,
} from './cc/navigation.ts';

export { capsuleHref, nodeHref, recordHref, runFilesHref, runHref };

export type PlannerTab = 'live' | 'ablation';
export type FactoryStage = 'intent' | 'planner' | 'scheduler';
export type FactoryTaskTab = 'intent' | 'plan' | 'scheduler' | 'results';

export type FactoryEntry =
  | {
      view: 'softwareFactory';
      stage: FactoryStage;
      intentId?: string;
      planId?: string;
      runId?: string;
      tab?: PlannerTab;
    }
  | { view: 'softwareFactoryTasks' }
  | { view: 'softwareFactoryTask'; intentId: string; taskTab: FactoryTaskTab }
  | LegacyFactoryEntry
  | { view: 'capsuleSwarm'; swarmRunId?: string };

const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$/;

export function navigationSection(entry?: FactoryEntry) {
  if (!entry) return undefined;
  return entry.view === 'capabilityCapsules' || entry.view === 'capsuleSwarm'
    ? 'capabilityCapsules' : 'softwareFactory';
}

export function capsuleSwarmHref(runId?: string): string {
  return runId ? `#capsule-swarm/${encodeURIComponent(runId)}` : '#capsule-swarm';
}

export function factoryHref(stage?: FactoryStage, id?: string): string {
  if (!stage) return '#factory';
  if (!id) return `#factory/${stage}`;
  return `#factory/${stage}/${encodeURIComponent(id)}`;
}

export function factoryTaskHref(intentId: string, tab: FactoryTaskTab = 'intent'): string {
  return `#factory/task/${encodeURIComponent(intentId)}/${tab}`;
}

export function plannerHref(plan?: string, tab?: PlannerTab): string {
  const base = plan ? `#factory/planner/${encodeURIComponent(plan)}` : '#factory/planner';
  if (tab && tab !== 'live') {
    return `${base}?tab=${encodeURIComponent(tab)}`;
  }
  return base;
}

export function readFactoryEntry(hash: string): FactoryEntry | undefined {
  if (!hash || !hash.startsWith('#')) return undefined;

  const swarmMatch = /^#\/?(?:(?:software-)?factory\/)?capsule-swarm(?:\/([^/?#]+))?\/?$/.exec(hash);
  if (swarmMatch) {
    try {
      const swarmRunId = swarmMatch[1] ? decodeURIComponent(swarmMatch[1]) : undefined;
      return !swarmRunId || SAFE_ID.test(swarmRunId) ? { view: 'capsuleSwarm', swarmRunId } : undefined;
    } catch {
      return undefined;
    }
  }

  if (/^#\/?(?:software-)?factory(?:\/tasks)?\/?$/.test(hash)) {
    return { view: 'softwareFactoryTasks' };
  }

  const taskMatch = /^#\/?(?:software-)?factory\/task\/([^/?#]+)(?:\/(intent|plan|scheduler|results))?\/?$/.exec(hash);
  if (taskMatch) {
    try {
      const intentId = decodeURIComponent(taskMatch[1]);
      return SAFE_ID.test(intentId)
        ? { view: 'softwareFactoryTask', intentId, taskTab: (taskMatch[2] as FactoryTaskTab | undefined) ?? 'intent' }
        : undefined;
    } catch {
      return undefined;
    }
  }

  const studioMatch = /^#\/?(?:software-)?factory(?:\/(intent|planner|scheduler)(?:\/([^/?#]+))?)?\/?(?:\?([^#]*))?$/.exec(hash);
  if (studioMatch) {
    try {
      const stage: FactoryStage = (studioMatch[1] as FactoryStage | undefined) ?? 'intent';
      const id = studioMatch[2] ? decodeURIComponent(studioMatch[2]) : undefined;
      if (id && !SAFE_ID.test(id)) return undefined;
      const query = new URLSearchParams(studioMatch[3]);
      const rawTab = query.get('tab');
      const tab: PlannerTab | undefined =
        stage === 'planner' && (rawTab === 'live' || rawTab === 'ablation') ? rawTab : undefined;
      const fromIntent = query.get('intent') ?? undefined;
      const fromPlan = query.get('plan') ?? undefined;
      if (fromIntent && !SAFE_ID.test(fromIntent)) return undefined;
      if (fromPlan && !SAFE_ID.test(fromPlan)) return undefined;
      return {
        view: 'softwareFactory',
        stage,
        ...(stage === 'intent' && id ? { intentId: id } : {}),
        ...(stage === 'planner' && id ? { planId: id } : {}),
        ...(stage === 'planner' && fromIntent ? { intentId: fromIntent } : {}),
        ...(stage === 'scheduler' && id ? { runId: id } : {}),
        ...(stage === 'scheduler' && fromPlan ? { planId: fromPlan } : {}),
        ...(tab ? { tab } : {}),
      };
    } catch {
      return undefined;
    }
  }

  const legacyPlannerMatch = /^#\/?(?:planner|factory-planner)(?:\/([^/?#]+))?\/?(?:\?([^#]*))?$/.exec(hash);
  if (legacyPlannerMatch) {
    try {
      const id = legacyPlannerMatch[1] ? decodeURIComponent(legacyPlannerMatch[1]) : undefined;
      if (id && !SAFE_ID.test(id)) return undefined;
      const query = new URLSearchParams(legacyPlannerMatch[2]);
      const rawTab = query.get('tab');
      const tab: PlannerTab | undefined = rawTab === 'live' || rawTab === 'ablation' ? rawTab : undefined;
      const fromIntent = query.get('intent') ?? undefined;
      if (fromIntent && !SAFE_ID.test(fromIntent)) return undefined;
      return {
        view: 'softwareFactory',
        stage: 'planner',
        ...(id ? { planId: id } : {}),
        ...(fromIntent ? { intentId: fromIntent } : {}),
        ...(tab ? { tab } : {}),
      };
    } catch {
      return undefined;
    }
  }

  return readLegacyFactoryEntry(hash);
}
