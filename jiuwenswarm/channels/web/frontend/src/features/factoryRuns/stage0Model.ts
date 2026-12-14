import type {
  Stage0AdvisorOption,
  Stage0Question,
  Stage0QuestionOption,
  Stage0Session,
  Stage0SystemFacts,
} from './stage0Api';

const GIB = 1024 ** 3;
const ANCHOR_ORDER = [
  'mode',
  'freedom',
  'safety_bar',
  'memory_limit',
  'context_length',
  'streaming',
  'harness',
] as const;

export type MemoryFeasibility = {
  weightGib: number | null;
  capacityGib: number | null;
  deficitGib: number;
  fillPercent: number;
  capacityMarkerPercent: number;
  spills: boolean;
  pool: string;
  capacityIsAllocatable: boolean;
  tone: 'good' | 'warn' | 'bad';
};

export type Stage0OptionAnchor = {
  key: (typeof ANCHOR_ORDER)[number];
  value: string;
};

export type Stage0DocRef = Pick<File, 'name' | 'size' | 'lastModified'>;

export type Stage0InputsSnapshot = {
  targetId: string;
  harnessName: string;
  prompt: string;
  docFiles: readonly Stage0DocRef[];
  slug: string;
  revision: string;
  repo: string;
};

export function stage0InputsSignature(inputs: Stage0InputsSnapshot): string {
  return JSON.stringify({
    targetId: inputs.targetId,
    harnessName: inputs.harnessName,
    prompt: inputs.prompt.trim(),
    docFiles: inputs.docFiles.map((f) => [f.name, f.size, f.lastModified]),
    slug: inputs.slug.trim(),
    revision: inputs.revision.trim(),
    repo: inputs.repo.trim(),
  });
}

export function isStage0InputsDirty(
  session: Stage0Session | null | undefined,
  analyzedSignature: string | null,
  currentSignature: string,
): boolean {
  return Boolean(
    session &&
      !session.locked &&
      analyzedSignature !== null &&
      currentSignature !== analyzedSignature,
  );
}

function finiteNum(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) ? value : null;
}

function round1(value: number): number {
  return Math.round(value * 10) / 10;
}

function round2(value: number): number {
  return Math.round(value * 100) / 100;
}

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value));
}

export function computeMemoryFeasibility(
  facts: Partial<Stage0SystemFacts> | null | undefined,
): MemoryFeasibility {
  const pool = facts?.default_pool || 'mem0';
  const misfits = Array.isArray(facts?.misfits) ? facts.misfits : [];
  const primaryMisfit = misfits.find((m) => m.pool === pool) ?? misfits[0] ?? null;

  const rawWeight = finiteNum(primaryMisfit?.model_weight_gib ?? facts?.model_weight_gib);
  const weightGib = rawWeight !== null && rawWeight >= 0 ? round2(rawWeight) : null;

  let capacityGib: number | null = null;
  let capacityIsAllocatable = false;
  const misfitCap = finiteNum(primaryMisfit?.pool_capacity_gib);
  const allocCap = finiteNum(facts?.allocatable_gib);
  const poolBytes = finiteNum(facts?.pool_capacity_bytes);

  if (misfitCap !== null && misfitCap > 0) {
    capacityGib = round2(misfitCap);
    capacityIsAllocatable = Boolean(primaryMisfit?.capacity_is_allocatable);
  } else if (allocCap !== null && allocCap > 0) {
    capacityGib = round2(allocCap);
    capacityIsAllocatable = true;
  } else if (poolBytes !== null && poolBytes > 0) {
    capacityGib = round2(poolBytes / GIB);
    capacityIsAllocatable = (facts?.probed_facts ?? []).some(
      (f) => f.label === 'pool_allocatable_gib',
    );
  }

  if (weightGib === null || capacityGib === null || capacityGib <= 0) {
    return {
      weightGib,
      capacityGib,
      deficitGib: 0,
      fillPercent: 0,
      capacityMarkerPercent: capacityGib !== null && capacityGib > 0 ? 100 : 0,
      spills: false,
      pool,
      capacityIsAllocatable,
      tone: 'warn',
    };
  }

  const spills = Boolean(primaryMisfit) || weightGib > capacityGib;
  const rawDeficit = finiteNum(primaryMisfit?.deficit_gib);
  const deficitGib = spills
    ? round2(rawDeficit !== null && rawDeficit > 0 ? rawDeficit : Math.max(0, weightGib - capacityGib))
    : 0;

  if (spills && weightGib > 0) {
    return {
      weightGib,
      capacityGib,
      deficitGib,
      fillPercent: 100,
      capacityMarkerPercent: round1(clamp((capacityGib / weightGib) * 100, 5, 99)),
      spills: true,
      pool,
      capacityIsAllocatable,
      tone: 'bad',
    };
  }

  const fillPercent = round1(clamp((weightGib / capacityGib) * 100, 0, 100));
  return {
    weightGib,
    capacityGib,
    deficitGib: 0,
    fillPercent,
    capacityMarkerPercent: 100,
    spills: false,
    pool,
    capacityIsAllocatable,
    tone: fillPercent >= 85 ? 'warn' : 'good',
  };
}

function impactRank(impact: Stage0Question['impact']): number {
  if (typeof impact === 'number' && Number.isFinite(impact)) return impact;
  const key = String(impact ?? '').toLowerCase();
  if (key === 'high') return 90;
  if (key === 'medium') return 60;
  if (key === 'low') return 30;
  return 0;
}

export function sortStage0Questions(questions: readonly Stage0Question[]): Stage0Question[] {
  return questions
    .map((q, index) => ({ q, index }))
    .sort((a, b) => {
      if (Boolean(a.q.blocking) !== Boolean(b.q.blocking)) {
        return a.q.blocking ? -1 : 1;
      }
      const diff = impactRank(b.q.impact) - impactRank(a.q.impact);
      return diff !== 0 ? diff : a.index - b.index;
    })
    .map((entry) => entry.q);
}

type AdvisorLookup =
  | ReadonlyMap<string, Stage0AdvisorOption>
  | Readonly<Record<string, Stage0AdvisorOption>>;

function lookupAdvisor(
  id: string,
  advisorById?: AdvisorLookup,
): Stage0AdvisorOption | undefined {
  if (!advisorById) return undefined;
  if (advisorById instanceof Map) return advisorById.get(id);
  return (advisorById as Readonly<Record<string, Stage0AdvisorOption>>)[id];
}

export function extractOptionAnchors(
  option: Stage0QuestionOption,
  advisorById?: AdvisorLookup,
  questionId?: string,
): Stage0OptionAnchor[] {
  const bag = new Map<(typeof ANCHOR_ORDER)[number], string>();
  const put = (key: (typeof ANCHOR_ORDER)[number], raw: unknown) => {
    if (raw === undefined || raw === null || raw === '') return;
    if (key === 'context_length') {
      const text = String(raw).trim();
      bag.set(key, /^\d+$/.test(text) ? `${text} tokens` : text);
      return;
    }
    if (key === 'streaming') {
      bag.set(key, typeof raw === 'boolean' ? String(raw) : String(raw).trim());
      return;
    }
    bag.set(key, String(raw));
  };

  const advisor = lookupAdvisor(option.id, advisorById);
  if (advisor) {
    put('mode', advisor.patch?.mode ?? advisor.mode);
    put('freedom', advisor.patch?.freedom ?? advisor.freedom);
    put('safety_bar', advisor.patch?.safety_bar ?? advisor.safety_bar);
    put('memory_limit', advisor.patch?.memory_limit);
    put('context_length', advisor.patch?.context_length);
    put('streaming', advisor.patch?.streaming);
    put('harness', advisor.patch?.harness);
  }

  for (const source of [option.patch, option.anchors]) {
    if (!source || typeof source !== 'object') continue;
    for (const key of ANCHOR_ORDER) {
      if (key in source) put(key, (source as Record<string, unknown>)[key]);
    }
  }

  if (questionId && bag.size === 0) {
    if (questionId === 'streaming' && (option.id === 'true' || option.id === 'false')) {
      put('streaming', option.id);
    } else if (questionId === 'context_length' && option.id !== 'keep_unset') {
      put('context_length', option.id);
    } else if (
      questionId === 'memory_limit' ||
      questionId === 'memory_candidate' ||
      questionId.startsWith('unit_basis')
    ) {
      put('memory_limit', option.id);
    } else if (questionId === 'harness_conflict') {
      put('harness', option.id);
    } else if (questionId === 'mode' || questionId === 'freedom' || questionId === 'safety_bar') {
      put(questionId, option.id);
    }
  }

  const ordered: Stage0OptionAnchor[] = [];
  for (const key of ANCHOR_ORDER) {
    const value = bag.get(key);
    if (value !== undefined) ordered.push({ key, value });
  }
  return ordered;
}

export function remainingBlockingCount(session: Stage0Session | null | undefined): number {
  const plan = session?.stage0_plan;
  if (!plan) return 0;
  const listed = (plan.questions ?? []).filter((q) => Boolean(q.blocking)).length;
  return Math.max(listed, Number(plan.total_blocking_questions ?? 0));
}

export function canLockStage0(session: Stage0Session | null | undefined): boolean {
  if (!session || session.locked) return false;
  const plan = session.stage0_plan;
  if (!plan) return false;
  return plan.state === 'READY_TO_LOCK' && remainingBlockingCount(session) === 0;
}

export function canCompileStage0(session: Stage0Session | null | undefined): boolean {
  return Boolean(session && session.locked && session.overlay_check?.ok);
}

export const formatStage0Cell = (value: unknown): string =>
  value == null ? 'UNSET' : typeof value === 'object' ? JSON.stringify(value) : String(value);

export function nextPollDelayMs(
  consecutiveErrors: number,
  baseMs = 1200,
  maxMs = 15000,
): number {
  const safeBase = Math.max(100, baseMs);
  const safeMax = Math.max(safeBase, maxMs);
  if (!Number.isFinite(consecutiveErrors) || consecutiveErrors <= 0) {
    return safeBase;
  }
  const factor = 2 ** Math.min(Math.floor(consecutiveErrors), 10);
  return Math.min(safeMax, Math.round(safeBase * factor));
}
