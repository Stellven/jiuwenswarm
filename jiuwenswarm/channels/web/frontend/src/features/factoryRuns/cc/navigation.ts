export type PlannerTab = 'live' | 'ablation';
export type FactoryStage = 'intent' | 'planner' | 'scheduler';

export type FactoryEntry =
  | {
      view: 'softwareFactory';
      stage: FactoryStage;
      intentId?: string;
      planId?: string;
      runId?: string;
      tab?: PlannerTab;
    }
  | { view: 'capabilityCapsules'; capsule?: string }
  | {
      view: 'factoryRuns';
      run?: string;
      file?: string;
      record?: string;
      node?: string;
      panel?: 'contract' | 'artifacts' | 'graph';
    };

const SAFE_ID = /^[A-Za-z0-9][A-Za-z0-9_.-]{0,199}$/;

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

export function capsuleHref(name?: string): string {
  return name ? `#capsules/${encodeURIComponent(name)}` : '#capsules';
}

export function runHref(run?: string, file?: string): string {
  if (!run) return '#factory-run';
  const query = file ? `?file=${encodeURIComponent(file)}` : '';
  return `#factory-run/${encodeURIComponent(run)}${query}`;
}

export function recordHref(run: string, record: string): string {
  return `${runHref(run)}?record=${encodeURIComponent(record)}`;
}

export function runFilesHref(run: string): string {
  return `${runHref(run)}?panel=artifacts`;
}

export function nodeHref(run: string, node: string, panel?: 'contract' | 'graph'): string {
  return `${runHref(run)}?node=${encodeURIComponent(node)}${panel ? `&panel=${panel}` : ''}`;
}

export function readFactoryEntry(hash: string): FactoryEntry | undefined {
  if (!hash || !hash.startsWith('#')) return undefined;

  const studioMatch = /^#factory(?:\/(intent|planner|scheduler)(?:\/([^/?#]+))?)?(?:\?([^#]*))?$/.exec(hash);
  if (studioMatch) {
    try {
      const stage: FactoryStage = (studioMatch[1] as FactoryStage | undefined) ?? 'intent';
      const id = studioMatch[2] ? decodeURIComponent(studioMatch[2]) : undefined;
      if (id && !SAFE_ID.test(id)) return undefined;
      const query = new URLSearchParams(studioMatch[3]);
      const rawTab = query.get('tab');
      const tab: PlannerTab | undefined = rawTab === 'live' || rawTab === 'ablation' ? rawTab : undefined;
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

  const legacyPlannerMatch = /^#(?:planner|factory-planner)(?:\/([^/?#]+))?(?:\?([^#]*))?$/.exec(hash);
  if (legacyPlannerMatch) {
    try {
      const id = legacyPlannerMatch[1] ? decodeURIComponent(legacyPlannerMatch[1]) : undefined;
      if (id && !SAFE_ID.test(id)) return undefined;
      const rawTab = new URLSearchParams(legacyPlannerMatch[2]).get('tab');
      const tab: PlannerTab | undefined = rawTab === 'live' || rawTab === 'ablation' ? rawTab : undefined;
      return {
        view: 'softwareFactory',
        stage: 'planner',
        ...(id ? { planId: id } : {}),
        ...(tab ? { tab } : {}),
      };
    } catch {
      return undefined;
    }
  }

  const match = /^#(capsules|factory-run)(?:\/([^/?#]+))?(?:\?([^#]*))?$/.exec(hash);
  if (!match) return undefined;
  try {
    const id = match[2] ? decodeURIComponent(match[2]) : undefined;
    if (id && !SAFE_ID.test(id)) return undefined;
    if (match[1] === 'capsules') return { view: 'capabilityCapsules', capsule: id };
    const query = new URLSearchParams(match[3]);
    const file = query.get('file');
    const node = id && query.get('node');
    const panel = query.get('panel');
    return {
      view: 'factoryRuns',
      run: id,
      file: id && file ? file : undefined,
      ...(id && query.get('record') ? { record: query.get('record')! } : {}),
      ...(node && SAFE_ID.test(node) ? { node } : {}),
      ...(id && panel === 'artifacts' ? { panel } : node && (panel === 'contract' || panel === 'graph') ? { panel } : {}),
    };
  } catch {
    return undefined;
  }
}
