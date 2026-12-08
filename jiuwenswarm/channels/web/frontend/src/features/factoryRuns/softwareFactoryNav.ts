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
export type CockpitLoop = 'overview' | 'benchmark' | 'factory' | 'lab' | 'rsi';

const VALID_COCKPIT_LOOPS = new Set<CockpitLoop>(['overview', 'benchmark', 'factory', 'lab', 'rsi']);

export type FactoryEntry =
  | {
      view: 'cockpit';
      loop: CockpitLoop;
      sub?: string;
      trace?: string;
    }
  | {
      view: 'softwareFactory';
      stage: FactoryStage;
      intentId?: string;
      planId?: string;
      runId?: string;
      tab?: PlannerTab;
    }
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

export function cockpitHref(
  loop: CockpitLoop = 'overview',
  options?: { sub?: string; trace?: string },
): string {
  const params = new URLSearchParams();
  if (loop && loop !== 'overview') {
    params.set('loop', loop);
  }
  if (options?.sub) {
    params.set('sub', options.sub);
  }
  if (options?.trace) {
    params.set('trace', options.trace);
  }
  const qs = params.toString();
  return qs ? `#factory/cockpit?${qs}` : '#factory/cockpit';
}

export function factoryHref(stage?: FactoryStage, id?: string): string {
  if (!stage) return '#factory';
  if (!id) return `#factory/${stage}`;
  return `#factory/${stage}/${encodeURIComponent(id)}`;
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

  const cockpitMatch = /^#\/?(?:(?:software-)?factory\/)?cockpit\/?(?:\?([^#]*))?$/.exec(hash);
  if (cockpitMatch) {
    try {
      const query = new URLSearchParams(cockpitMatch[1]);
      const rawLoop = (query.get('loop') ?? 'overview') as CockpitLoop;
      const loop: CockpitLoop = VALID_COCKPIT_LOOPS.has(rawLoop) ? rawLoop : 'overview';
      const rawSub = query.get('sub') ?? undefined;
      const rawTrace = query.get('trace') ?? undefined;
      if (rawSub && !SAFE_ID.test(rawSub)) return undefined;
      if (rawTrace && !/^[A-Za-z0-9_.:-]{1,200}$/.test(rawTrace)) return undefined;
      return {
        view: 'cockpit',
        loop,
        ...(rawSub ? { sub: rawSub } : {}),
        ...(rawTrace ? { trace: rawTrace } : {}),
      };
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
