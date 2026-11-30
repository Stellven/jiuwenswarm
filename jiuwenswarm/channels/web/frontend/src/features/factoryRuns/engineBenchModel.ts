export type EngineRow = {
  schema: 'engine-bench/1';
  id: string;
  kind: 'performance' | 'load' | 'accuracy';
  date?: string;
  run?: string;
  arm?: string;
  comparison_group?: string | null;
  // From the dataset's report metadata: the arm's part in the comparison and its display title.
  role?: ArmRole;
  arm_title?: string;
  label?: 'measured' | 'indicative';
  engine?: { name?: string; image?: string; binary?: string; commit?: string; sha256?: string } | null;
  pack?: {
    name?: string;
    format?: string;
    bytes?: number;
    bits_per_weight?: number;
    census_digest?: string;
    census?: unknown;
  } | null;
  settings?: {
    b?: number;
    ub?: number;
    moe_cache_mib?: number;
    ctx?: number;
    np?: number;
    cpu_moe?: boolean | number;
    fitt?: number;
  } | null;
  request?: {
    name?: string;
    prompt_tokens?: number;
    n_predict?: number;
    state?: 'cold' | 'warm' | 'follow-up';
    repeat?: number;
    generated_tokens?: number;
    cached_tokens?: number;
    prefill_chunks?: number[];
  } | null;
  metrics?: Partial<Record<Metric, number>> | null;
  memory?: {
    peak_rss?: number;
    peak_cgroup_mib?: number;
    min_available?: number;
    device?: Partial<Record<Device, number>> | null;
    budget?: number;
    fit_margin?: number;
  } | null;
  quiet?: { load1?: number; processes?: unknown; eligible?: boolean | null; reason?: string } | null;
  source_excerpt?: Record<string, string | number>;
  launch_verdict?: QuietVerdict;
  corrected_verdict?: QuietVerdict;
  source: EngineSource;
  sources?: EngineSource[];
  attempt_id?: string;
  test?: string;
  n?: number;
  acc?: number;
  reference_acc?: number;
  delta?: number;
  interval?: { lo?: number; hi?: number } | null;
  margin?: number;
  verdict?: string;
  error?: string | null;
};

export type QuietVerdict = { status: string; reasons: string[] };
export type EngineSource = { path: string; line?: number; record?: string | number; sha256?: string };
export type ArmRole = 'baseline' | 'candidate' | 'control';
export type ReportMeta = {
  title?: string;
  summary?: string;
  headline?: string;
  acceptance?: string;
  method?: string[];
  runs?: Record<string, string>;
  arms?: { run: string; arm: string; role: ArmRole; title?: string | null }[];
};
export type Benchmark = {
  schema: 'engine-bench/1';
  status: 'ready' | 'unavailable';
  rows: EngineRow[];
  report?: ReportMeta;
};
export type Metric = 'ttft_ms' | 'decode_tps' | 'prefill_tps' | 'total_ms' | 'load_s' | 'server_prefill_ms';
export type Device = 'model' | 'kv' | 'compute' | 'moe_cache';

export const devices: [Device, string][] = [
  ['model', 'Model'],
  ['kv', 'KV cache'],
  ['compute', 'Compute'],
  ['moe_cache', 'MoE cache'],
];

export const numeric = (value: unknown): value is number => typeof value === 'number' && Number.isFinite(value);
export const fmt = (value: number, digits = 1) => value.toLocaleString('en-US', { maximumFractionDigits: digits });

export const chartRequestGroups = ['warm', 'startup', 'cold', 'cold-unknown'] as const;
export type ChartRequestGroup = (typeof chartRequestGroups)[number];

export const requestGroupLabels = {
  warm: 'Warm server',
  startup: 'First request after start',
  cold: 'After page drop',
  'cold-unknown': 'Cold request',
  'follow-up': 'Follow-up',
} as const;

export function requestIndexFromPointer(pointer?: string | number) {
  const index = typeof pointer === 'string' ? /^\/rows\/(0|[1-9]\d*)$/.exec(pointer)?.[1] : undefined;
  return index === undefined || !Number.isSafeInteger(Number(index)) ? undefined : Number(index);
}

function requestGroup(state?: string, requestIndex?: number) {
  if (state === 'cold') {
    if (requestIndex === 0) return 'startup';
    if (requestIndex !== undefined && requestIndex > 0) return 'cold';
    return 'cold-unknown';
  }
  if (state === 'warm' || state === 'follow-up') return state;
  return undefined;
}

export function requestStateLabel(state?: string, requestIndex?: number) {
  const group = requestGroup(state, requestIndex);
  return group ? requestGroupLabels[group] : state;
}

export function requestIndexFromSpeedSource(source?: Partial<EngineSource>) {
  // The primary speed source is ordered within one server load. TTFT
  // sidecars and filtered summaries have their own, unrelated row numbers.
  return source?.path && /(?:^|[./])speed\.json$/.test(source.path)
    ? requestIndexFromPointer(source.record)
    : undefined;
}

export function engineRequestGroup(row: EngineRow) {
  return requestGroup(row.request?.state, requestIndexFromSpeedSource(row.source));
}

export function engineRequestLabel(row: EngineRow) {
  const group = engineRequestGroup(row);
  return group ? requestGroupLabels[group] : row.request?.state;
}

export function mmluSummary(n: number, baselinePct: number, candidatePct: number) {
  return `MMLU zero-shot, ${n} questions: ${baselinePct.toFixed(1)}% vs ${candidatePct.toFixed(1)}%`;
}

// A paired accuracy row names its test; without a name it is described as a paired accuracy test.
export function accuracySummary(test: string | undefined, n: number, referencePct: number, candidatePct: number) {
  return `${test || 'Paired accuracy'}, ${n} questions: ${referencePct.toFixed(1)}% vs ${candidatePct.toFixed(1)}%`;
}

// Report arms are the baseline and candidates the dataset metadata names. Without metadata (no row has a
// role) every first-request measurement is shown and nothing is compared.
export function isReportArm(row: EngineRow) {
  if (row.kind === 'accuracy' || row.request?.state === 'follow-up') return false;
  return row.role === 'baseline' || row.role === 'candidate';
}

export function reportArms(rows: EngineRow[]) {
  const annotated = rows.some((row) => row.role);
  return rows.filter((row) => annotated ? isReportArm(row) : row.kind !== 'accuracy' && row.request?.state !== 'follow-up');
}

export function excluded(row: EngineRow) {
  return Boolean(
    row.error || (row.corrected_verdict ? row.corrected_verdict.status !== 'accepted' : row.quiet?.eligible === false),
  );
}

export function armLabel(row: EngineRow) {
  if (row.arm_title) return row.arm_title;
  return [row.arm, engineName(row), row.pack?.format ?? row.pack?.name].filter(Boolean).join(' · ') || 'Unknown arm';
}

export function engineName(row: EngineRow) {
  return row.engine?.name?.replace(/prefix[- ]store/gi, 'prefix reuse');
}

export function quietStatus(row: EngineRow) {
  if (row.quiet?.eligible === false) return `Excluded · ${row.quiet.reason || 'Quiet gate failed'}`;
  if (row.quiet?.eligible === true) return 'Quiet gate passed';
  return 'Quiet gate unrecorded';
}

export function evidenceLabel(row: EngineRow) {
  if (row.label === 'measured') return 'Measured';
  if (row.label === 'indicative') return 'Indicative';
  return 'Unmeasured';
}

export function sourceRef({ path, line, record }: EngineSource) {
  return `${path}${line == null ? '' : `:${line}`}${record == null ? '' : ` · ${record}`}`;
}

export function armKey(row: EngineRow) {
  const { engine, pack, settings } = row;
  return JSON.stringify([
    row.run,
    row.arm,
    engine?.sha256 ?? engine?.commit ?? engine?.image ?? engine?.binary ?? engine?.name,
    pack?.name,
    pack?.format,
    pack?.census_digest,
    settings?.b,
    settings?.ub,
    settings?.moe_cache_mib,
    settings?.ctx,
    settings?.np,
    settings?.cpu_moe,
    settings?.fitt,
  ]);
}

export function groupBy<T>(items: T[], key: (item: T) => string) {
  const groups = new Map<string, T[]>();
  for (const item of items) {
    const id = key(item);
    const group = groups.get(id);
    if (group) group.push(item);
    else groups.set(id, [item]);
  }
  return groups;
}

export type Ratio = { candidate: EngineRow; baselines: EngineRow[]; value: number; totalSpeedup?: number };

export function ratios(rows: EngineRow[]): Ratio[] {
  const eligible = rows.filter(
    (row) =>
      isReportArm(row) &&
      row.kind === 'performance' &&
      !excluded(row) &&
      Boolean(row.request?.name) &&
      numeric(row.request?.prompt_tokens) &&
      Boolean(row.request?.state) &&
      numeric(row.metrics?.ttft_ms) &&
      row.metrics.ttft_ms > 0,
  );
  const baseline = eligible.filter((row) => row.role === 'baseline');
  return eligible.flatMap((candidate) => {
    if (
      candidate.role !== 'candidate' ||
      (candidate.corrected_verdict?.status ?? (candidate.quiet?.eligible ? 'accepted' : '')) !== 'accepted'
    )
      return [];
    const baselines = baseline.filter(
      (row) =>
        row.request?.name === candidate.request?.name &&
        row.request?.prompt_tokens === candidate.request?.prompt_tokens &&
        row.request?.state === candidate.request?.state,
    );
    if (!baselines.length) return [];
    const peers = eligible.filter(
      (row) =>
        row.arm === candidate.arm &&
        row.request?.name === candidate.request?.name &&
        row.request?.prompt_tokens === candidate.request?.prompt_tokens &&
        row.request?.state === candidate.request?.state,
    );
    const totals = (samples: EngineRow[]) =>
      samples.map((row) => row.metrics?.total_ms).filter((value): value is number => numeric(value) && value > 0);
    const baselineTotals = totals(baselines);
    const candidateTotals = totals(peers);
    return [
      {
        candidate,
        baselines,
        value: median(baselines.map((row) => row.metrics!.ttft_ms!)) / median(peers.map((row) => row.metrics!.ttft_ms!)),
        totalSpeedup:
          candidateTotals.length && baselineTotals.length
            ? median(baselineTotals) / median(candidateTotals)
            : undefined,
      },
    ];
  });
}

export function median(values: number[]) {
  const sorted = [...values].sort((a, b) => a - b);
  const middle = Math.floor(sorted.length / 2);
  return sorted.length % 2 ? sorted[middle] : (sorted[middle - 1] + sorted[middle]) / 2;
}

// Arms in lab order: A first, then the letters in order.
export function armOrder(a: EngineRow, b: EngineRow) {
  return armLabel(a).localeCompare(armLabel(b));
}
