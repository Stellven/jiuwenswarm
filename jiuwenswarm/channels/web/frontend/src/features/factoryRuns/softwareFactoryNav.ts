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
export type CockpitLoop = 'overview' | 'benchmark' | 'factory' | 'lab' | 'rsi' | 'cc_factory' | 'track_b';

const VALID_COCKPIT_LOOPS = new Set<CockpitLoop>(['overview', 'benchmark', 'factory', 'lab', 'rsi', 'cc_factory', 'track_b']);

export type FactoryEntry =
  | {
      view: 'optimize';
    }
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

export function optimizeHref(): string {
  return '#factory/optimize';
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

  if (/^#\/?(?:(?:software-)?factory\/)?optimize\/?(?:\?[^#]*)?$/i.test(hash)) {
    return { view: 'optimize' };
  }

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

/**
 * Resolve Software Factory / Cockpit routes from hash first, then direct URL pathnames
 * (e.g. ``/software-factory`` or ``/software-factory/cockpit``) so shared direct links
 * open straight into the live Cockpit tab without requiring a ``#`` fragment.
 */
export function readFactoryLocation(
  hash: string,
  pathname = '',
  search = '',
): FactoryEntry | undefined {
  const fromHash = readFactoryEntry(hash);
  if (fromHash) return fromHash;

  const cleanPath = (pathname || '').trim();
  const qs = search && search.startsWith('?') ? search.slice(1) : search;
  const params = qs ? new URLSearchParams(qs) : null;
  const viewParam = params?.get('view')?.trim().toLowerCase();

  if (!cleanPath || cleanPath === '/') {
    if (viewParam === 'cockpit') {
      params?.delete('view');
      const rest = params?.toString();
      return readFactoryEntry(rest ? `#software-factory/cockpit?${rest}` : '#software-factory/cockpit');
    }
    if (viewParam === 'optimize' || viewParam === 'simple') {
      return { view: 'optimize' };
    }
    if (params && (params.has('loop') || params.has('sub') || params.has('trace'))) {
      return readFactoryEntry(`#software-factory/cockpit?${qs}`);
    }
    return undefined;
  }

  const optimizePathMatch = /^\/(?:(?:software-)?factory\/)?optimize\/?$/i.exec(cleanPath);
  if (optimizePathMatch) {
    if (viewParam === 'cockpit') {
      params?.delete('view');
      const rest = params?.toString();
      return readFactoryEntry(rest ? `#software-factory/cockpit?${rest}` : '#software-factory/cockpit');
    }
    return { view: 'optimize' };
  }

  const cockpitPathMatch = /^\/(?:(?:software-)?factory(?:\/cockpit)?|cockpit)\/?$/i.exec(cleanPath);
  if (cockpitPathMatch) {
    if (viewParam === 'optimize' || viewParam === 'simple') {
      return { view: 'optimize' };
    }
    return readFactoryEntry(qs ? `#software-factory/cockpit?${qs}` : '#software-factory/cockpit');
  }

  const stagePathMatch = /^\/(?:software-)?factory\/(intent|planner|scheduler)(?:\/([^/?#]+))?\/?$/i.exec(cleanPath);
  if (stagePathMatch) {
    const stage = stagePathMatch[1].toLowerCase();
    const idSeg = stagePathMatch[2] ? `/${stagePathMatch[2]}` : '';
    const suffix = qs ? `?${qs}` : '';
    return readFactoryEntry(`#software-factory/${stage}${idSeg}${suffix}`);
  }

  return undefined;
}
