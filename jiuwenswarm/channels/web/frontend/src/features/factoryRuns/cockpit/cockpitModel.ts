/**
 * Pure presentation & geometry model for the 3-Loop Cockpit (Overview + Live Benchmarking + Artifacts).
 * Kept DOM-free so every helper can be unit-tested directly with Node + esbuild.
 */
import type {
  BenchmarkDimensionKey,
  CapabilityStatus,
  CockpitLineage,
  CockpitSlot,
  CockpitSnapshot,
  LabRequestDetail,
  LabRequestSummary,
  LiveBenchmarkPoint,
} from './cockpitApi';

export type CockpitLoopTab = 'overview' | 'benchmark' | 'factory' | 'lab' | 'rsi';
export type LabSubTab = 'split' | 'manager' | 'agent' | 'reports';
export type LabQueueFilter = 'all' | 'active' | 'reported' | 'blocked';
export type RsiSubTab = 'deck' | 'observer' | 'orchestrator' | 'iterator';

export interface E2EStepDescriptor {
  idx: number;
  short: string;
  title: string;
  loop: 0 | 1 | 2;
  arc: null | 1 | 2 | 3 | 4;
  tab: CockpitLoopTab;
  sub: string;
  artifactKind: CockpitArtifactKind;
  artifactLabel: string;
}

export type CockpitArtifactKind =
  | 'intent_contract'
  | 'plan_json'
  | 'release_manifest'
  | 'lab_mailbox'
  | 'lab_report'
  | 'rsi_observer'
  | 'rsi_diagnosis'
  | 'rsi_iterator';

export interface CockpitArtifactPayload {
  kind: CockpitArtifactKind;
  loopLabel: string;
  accentColor: string;
  filename: string;
  path: string;
  schema: string;
  sha256: string;
  content: string;
}

export const E2E_STEPS: E2EStepDescriptor[] = [
  {
    idx: 0,
    short: 'Intent',
    title: 'Step 1/8 · Intent Contract Freeze',
    loop: 0,
    arc: null,
    tab: 'factory',
    sub: 'intent',
    artifactKind: 'intent_contract',
    artifactLabel: 'contract.json',
  },
  {
    idx: 1,
    short: 'Planner',
    title: 'Step 2/8 · Intent -> Planner (TaskGraph)',
    loop: 0,
    arc: null,
    tab: 'factory',
    sub: 'planner',
    artifactKind: 'plan_json',
    artifactLabel: 'plan.json',
  },
  {
    idx: 2,
    short: 'Scheduler',
    title: 'Step 3/8 · Planner -> Scheduler (Seal)',
    loop: 0,
    arc: 1,
    tab: 'factory',
    sub: 'scheduler',
    artifactKind: 'release_manifest',
    artifactLabel: 'release.json',
  },
  {
    idx: 3,
    short: 'Lab Mgr',
    title: 'Step 4/8 · Scheduler -> Lab Manager',
    loop: 1,
    arc: null,
    tab: 'lab',
    sub: 'manager',
    artifactKind: 'lab_mailbox',
    artifactLabel: 'mailbox.json',
  },
  {
    idx: 4,
    short: 'Lab Agent',
    title: 'Step 5/8 · Lab Agent (Hardware Verdict)',
    loop: 1,
    arc: 2,
    tab: 'lab',
    sub: 'agent',
    artifactKind: 'lab_report',
    artifactLabel: 'report.json',
  },
  {
    idx: 5,
    short: 'Observer',
    title: 'Step 6/8 · Lab -> RSI Observer (RO Sync)',
    loop: 2,
    arc: 3,
    tab: 'rsi',
    sub: 'observer',
    artifactKind: 'rsi_observer',
    artifactLabel: 'receipt.json',
  },
  {
    idx: 6,
    short: 'Orchestrator',
    title: 'Step 7/8 · Observer -> RSI Orchestrator',
    loop: 2,
    arc: null,
    tab: 'rsi',
    sub: 'orchestrator',
    artifactKind: 'rsi_diagnosis',
    artifactLabel: 'diagnosis.json',
  },
  {
    idx: 7,
    short: 'Iterator',
    title: 'Step 8/8 · Iterator -> Next Round Dispatch',
    loop: 2,
    arc: 4,
    tab: 'rsi',
    sub: 'iterator',
    artifactKind: 'rsi_iterator',
    artifactLabel: 'iteration.json',
  },
];

export const DIMENSION_META: Record<
  BenchmarkDimensionKey,
  { num: string; title: string; shortLabel: string; color: string; dash: string; ceilingHint: string }
> = {
  decode: {
    num: '1',
    title: 'DECODE THROUGHPUT',
    shortLabel: 'Decode',
    color: '#2563eb',
    dash: '5,3',
    ceilingHint: 'Roofline: 54.8 tok/s bandwidth',
  },
  ttft: {
    num: '2',
    title: 'PREFILL / TTFT',
    shortLabel: 'TTFT',
    color: '#7c3aed',
    dash: '5,3',
    ceilingHint: 'Roofline: 102 ms compute floor',
  },
  mem: {
    num: '3',
    title: 'MEMORY EFFICIENCY',
    shortLabel: 'Mem Eff',
    color: '#059669',
    dash: '3,3',
    ceilingHint: 'Guard <= 108 GiB · swap=0',
  },
  quality: {
    num: '4',
    title: 'QUALITY & EXACTNESS',
    shortLabel: 'Quality',
    color: '#0f172a',
    dash: '2,4',
    ceilingHint: 'Bit-Exact parity · SLA verified',
  },
  p99: {
    num: '5',
    title: 'P99 & STABILITY',
    shortLabel: 'P99 Stability',
    color: '#d97706',
    dash: '3,3',
    ceilingHint: 'Roofline: 14.5 ms tail latency',
  },
};

export const DIMENSION_ORDER: BenchmarkDimensionKey[] = ['decode', 'ttft', 'mem', 'quality', 'p99'];

export function shortSha(raw?: string | null, len = 14): string {
  if (!raw) return '—';
  const clean = raw.startsWith('sha256:') ? raw.slice(7) : raw;
  return clean.length > len ? `${clean.slice(0, len)}…` : clean;
}

export function capabilityBadgeMeta(status: CapabilityStatus): {
  label: string;
  pillClass: string;
  isLive: boolean;
} {
  switch (status) {
    case 'live':
      return { label: 'LIVE', pillClass: 'ck-pill-l2', isLive: true };
    case 'degraded_file_fallback':
      return { label: 'FILE FALLBACK', pillClass: 'ck-pill-amber', isLive: false };
    case 'degraded_offline':
      return { label: 'OFFLINE', pillClass: 'ck-pill-muted', isLive: false };
    case 'cli_only':
      return { label: 'CLI ONLY', pillClass: 'ck-pill-amber', isLive: false };
    case 'ready_for_pr':
      return { label: 'READY FOR PR', pillClass: 'ck-pill-bench', isLive: false };
    case 'planned_slot':
    default:
      return { label: 'PLANNED', pillClass: 'ck-pill-amber', isLive: false };
  }
}

/**
 * Determine the highest real E2E step (0..7) reached by the active lineage / benchmark round.
 * Never claims future steps that lack backing backend evidence.
 */
export function deriveCompletedStep(
  lineage: CockpitLineage | null,
  point: LiveBenchmarkPoint | null,
): number {
  if (!lineage && !point) return 0;
  if (lineage && (lineage.future_links?.child_intent_ids?.length > 0 || lineage.future_links?.admitted_cc_versions?.length > 0)) {
    return 7;
  }
  if ((lineage?.diagnoses?.length ?? 0) > 0 || point?.rsi_driver) {
    return 6;
  }
  if ((lineage?.rsi_handoffs?.length ?? 0) > 0) {
    return 5;
  }
  if (point?.measured || point?.report_sha256 || (lineage?.lab_requests ?? []).some((r) => Boolean(r.report_sha256))) {
    return 4;
  }
  if (point?.lab_request_id || (lineage?.lab_requests?.length ?? 0) > 0) {
    return 3;
  }
  if (point?.release_digest || (lineage?.deliveries?.length ?? 0) > 0 || lineage?.scheduler_run) {
    return 2;
  }
  if (lineage?.plan || point?.plan_id) {
    return 1;
  }
  return 0;
}

export function findMatchingLineage(
  snapshot: CockpitSnapshot | null,
  point: LiveBenchmarkPoint | null,
  traceQuery: string,
): CockpitLineage | null {
  const lineages = snapshot?.lineages ?? [];
  const q = traceQuery.trim().toLowerCase();
  if (q) {
    const byTrace = lineages.find((l) =>
      l.anchors.some((a) => a.toLowerCase().includes(q)) ||
      (l.task_id ?? '').toLowerCase().includes(q) ||
      l.lineage_id.toLowerCase().includes(q),
    );
    if (byTrace) return byTrace;
  }
  if (point) {
    const keys = [point.lab_request_id, point.run_id, point.plan_id, point.intent_run_id, point.report_sha256].filter(
      (v): v is string => Boolean(v),
    );
    const hit = lineages.find((l) => keys.some((k) => l.anchors.includes(k)));
    if (hit) return hit;
  }
  return lineages[0] ?? null;
}

export function isSnapshotActive(snapshot: CockpitSnapshot | null): boolean {
  if (!snapshot) return false;
  const f = snapshot.kpi.factory;
  const l = snapshot.kpi.lab;
  return (
    f.active_intents > 0 ||
    f.active_plans > 0 ||
    f.active_schedulers > 0 ||
    l.running_count > 0 ||
    snapshot.live_benchmark.in_flight_count > 0
  );
}

/**
 * Pure SVG coordinate calculator for LiveRooflineBenchmarkChart.
 * Maps Roofline percentages [35..100] onto SVG Y [220..28] and spaces series points across X [110..1130].
 */
export interface ChartPointCoord {
  x: number;
  y: number;
  val: number;
  point: LiveBenchmarkPoint;
  seriesIndex: number;
}

export function rooflineYForPct(pct: number): number {
  const clamped = Math.max(35, Math.min(100, pct));
  return Number((28 + ((100 - clamped) / 65) * 192).toFixed(1));
}

export function computeBenchmarkChartGeometry(
  series: LiveBenchmarkPoint[],
  focusDim: 'all' | BenchmarkDimensionKey,
): {
  measuredCoords: ChartPointCoord[];
  inFlightSlots: Array<{ x: number; point: LiveBenchmarkPoint }>;
  allX: number[];
} {
  const count = Math.max(1, series.length);
  const leftX = 110;
  const rightX = 1130;
  const allX = series.map((_, idx) => {
    if (count === 1) return 320;
    return Number((leftX + (idx / (count - 1)) * (rightX - leftX)).toFixed(1));
  });

  const measuredCoords: ChartPointCoord[] = [];
  const inFlightSlots: Array<{ x: number; point: LiveBenchmarkPoint }> = [];

  series.forEach((pt, idx) => {
    const x = allX[idx];
    if (!pt.measured) {
      inFlightSlots.push({ x, point: pt });
      return;
    }
    const rawVal =
      focusDim === 'all' ? pt.composite_pct : pt.dimensions[focusDim]?.pct ?? null;
    if (rawVal === null || rawVal === undefined) {
      return;
    }
    measuredCoords.push({
      x,
      y: rooflineYForPct(rawVal),
      val: rawVal,
      point: pt,
      seriesIndex: idx,
    });
  });

  return { measuredCoords, inFlightSlots, allX };
}

export interface LabArmComparisonRow {
  key: BenchmarkDimensionKey;
  metricName: string;
  directionHint: string;
  condition: string;
  referenceDisplay: string;
  candidateDisplay: string;
  rooflinePct: number | null;
  measured: boolean;
  guardFailed: boolean;
  verdictLabel: string;
  verdictTone: 'pass' | 'fail' | 'warn' | 'muted';
}

export function isLabRequestBlocked(req: LabRequestSummary, point?: LiveBenchmarkPoint | null): boolean {
  const st = String(req.state ?? '').toLowerCase();
  const vd = String(req.verdict ?? '').toLowerCase();
  if (st === 'failed' || st === 'rejected' || st === 'blocked') return true;
  if (req.valid === false || req.admission_ok === false) return true;
  if (['fail', 'failed', 'blocked', 'guard_fail', 'rejected', 'error'].includes(vd)) return true;
  if (point && point.measured && !point.guard_passed) return true;
  return false;
}

export function filterLabRequests(
  requests: LabRequestSummary[],
  filter: LabQueueFilter,
  pointsByReqId?: Map<string, LiveBenchmarkPoint>,
): LabRequestSummary[] {
  if (filter === 'all') return requests;
  return requests.filter((req) => {
    const st = String(req.state ?? '').toLowerCase();
    const blocked = isLabRequestBlocked(req, pointsByReqId?.get(req.request_id));
    if (filter === 'blocked') return blocked;
    if (filter === 'reported') return st === 'reported' && !blocked;
    if (filter === 'active') {
      return st === 'requested' || st === 'accepted' || st === 'running' || st === 'cancel_requested';
    }
    return true;
  });
}

function formatRefValue(key: BenchmarkDimensionKey, raw: unknown): string {
  if (raw === null || raw === undefined || raw === '') return '—';
  if (key === 'quality') {
    if (typeof raw === 'boolean') return raw ? 'Bit-Exact' : 'Mismatch';
    return String(raw);
  }
  const num = typeof raw === 'number' ? raw : Number(raw);
  if (!Number.isFinite(num)) return String(raw);
  if (key === 'decode') return `${num.toFixed(1)} tok/s`;
  if (key === 'ttft') return `${Math.round(num)} ms`;
  if (key === 'mem') {
    const gib = num > 1024 * 1024 ? num / (1024 ** 3) : num;
    return `${gib.toFixed(1)} GiB`;
  }
  if (key === 'p99') return `${num.toFixed(1)} ms`;
  return String(raw);
}

function pickRefMetric(metrics: Record<string, unknown> | undefined, keys: string[]): unknown {
  if (!metrics) return undefined;
  for (const k of keys) {
    if (metrics[k] !== undefined && metrics[k] !== null) return metrics[k];
  }
  return undefined;
}

/**
 * Build the 5-row Arm-by-Arm verified comparison table for Lab `Verified Reports & Arms`.
 * Remains 100% honest: unmeasured dimensions show `N/A (unmeasured)` with muted verdict.
 */
export function extractArmComparisonRows(
  req: LabRequestSummary | null,
  point: LiveBenchmarkPoint | null,
  detail?: LabRequestDetail | null,
): LabArmComparisonRow[] {
  const metrics = (detail?.metrics ?? req?.metrics ?? {}) as Record<string, unknown>;
  const defs: Array<{
    key: BenchmarkDimensionKey;
    metricName: string;
    directionHint: string;
    condition: string;
    refKeys: string[];
  }> = [
    {
      key: 'decode',
      metricName: 'decode_tokens_per_second',
      directionHint: 'higher better · primary',
      condition: 'warm · median',
      refKeys: ['reference:decode_tokens_per_second', 'baseline:decode_tokens_per_second', 'reference:decode'],
    },
    {
      key: 'ttft',
      metricName: 'client_ttft_ms',
      directionHint: 'lower better',
      condition: 'cold + warm',
      refKeys: ['reference:client_ttft_ms', 'baseline:client_ttft_ms', 'reference:ttft_ms'],
    },
    {
      key: 'mem',
      metricName: 'sampled_peak_memory_bytes',
      directionHint: 'hard guard <= 108 GiB',
      condition: 'cgroup peak · swap=0',
      refKeys: [
        'reference:sampled_peak_memory_bytes',
        'reference:cgroup_peak_memory_bytes',
        'baseline:sampled_peak_memory_bytes',
        'reference:sampled_peak_memory_gib',
      ],
    },
    {
      key: 'quality',
      metricName: 'bit_exact_parity',
      directionHint: 'mandatory check',
      condition: 'greedy · parity',
      refKeys: ['reference:bit_exact_parity', 'baseline:bit_exact_parity'],
    },
    {
      key: 'p99',
      metricName: 'p99_tail_latency_ms',
      directionHint: 'lower better',
      condition: 'cold-start tail',
      refKeys: ['reference:p99_tail_latency_ms', 'baseline:p99_tail_latency_ms', 'reference:p99_ms'],
    },
  ];

  return defs.map((def) => {
    const dim = point?.dimensions[def.key];
    const measured = Boolean(dim?.measured);
    const guardFailed = Boolean(dim?.guard_failed);
    const refRaw = pickRefMetric(metrics, def.refKeys);
    const referenceDisplay =
      refRaw !== undefined
        ? formatRefValue(def.key, refRaw)
        : def.key === 'quality' && measured
          ? 'reference'
          : '—';

    let candidateDisplay = 'N/A (unmeasured)';
    if (dim && dim.measured) {
      candidateDisplay = dim.delta && dim.delta !== 'baseline' ? `${dim.raw_display} (${dim.delta})` : dim.raw_display;
    }

    let verdictLabel = 'unmeasured';
    let verdictTone: LabArmComparisonRow['verdictTone'] = 'muted';
    if (measured) {
      if (guardFailed) {
        verdictLabel = 'guard fail';
        verdictTone = 'fail';
      } else if (def.key === 'p99' && dim && dim.pct !== null && dim.pct < 80) {
        verdictLabel = 'RSI diag';
        verdictTone = 'warn';
      } else {
        verdictLabel = def.key === 'mem' || def.key === 'quality' ? 'pass' : 'verified';
        verdictTone = 'pass';
      }
    }

    return {
      key: def.key,
      metricName: def.metricName,
      directionHint: def.directionHint,
      condition: def.condition,
      referenceDisplay,
      candidateDisplay,
      rooflinePct: measured && dim ? dim.pct : null,
      measured,
      guardFailed,
      verdictLabel,
      verdictTone,
    };
  });
}

// =========================================================================
// LOOP 3 RSI CONTROL DECK MODEL (Observer · Orchestrator · Iterator)
// =========================================================================

export interface RsiControlNode {
  id: string;
  name: string;
  shortLabel: string;
  x: number;
  y: number;
  w: number;
  tier: 'a1_live' | 'a2_a4_evolution';
  role: string;
  defaultDetail: string;
}

export const RSI_CONTROL_NODES: RsiControlNode[] = [
  {
    id: '01',
    name: 'Observe',
    shortLabel: '01 Observe',
    x: 90,
    y: 8,
    w: 84,
    tier: 'a1_live',
    role: 'Read-only SQLite + WAL snapshotter (network_mode: none)',
    defaultDetail: 'Polls Studio Factory & Lab receipts read-only; verifies mounts without touching production DBs.',
  },
  {
    id: '02',
    name: 'Triage',
    shortLabel: '02 Triage',
    x: 172,
    y: 42,
    w: 84,
    tier: 'a1_live',
    role: 'Observer nomination & schema-constrained local vote',
    defaultDetail: 'Publishes triage/context.json and ranks highest-headroom opportunities against policy gates.',
  },
  {
    id: '03',
    name: 'Handoff',
    shortLabel: '03 Handoff',
    x: 178,
    y: 102,
    w: 82,
    tier: 'a1_live',
    role: 'Deterministic report reconciler & 5 opening gates',
    defaultDetail: 'Cross-checks sealed releases, Lab report SHA-256 digests, and sealed baseline vs candidate arms.',
  },
  {
    id: '04',
    name: 'Diagnose',
    shortLabel: '04 Diagnose',
    x: 166,
    y: 162,
    w: 90,
    tier: 'a1_live',
    role: 'Dual-track read-only causal diagnosis (Lab + Observer)',
    defaultDetail: 'Ingests Lab request_diagnosis and Observer nominations; invokes read-only diagnosis within human budget.',
  },
  {
    id: '05',
    name: 'Iterate',
    shortLabel: '05 Iterate',
    x: 86,
    y: 194,
    w: 92,
    tier: 'a2_a4_evolution',
    role: 'Private cross-build screening inside rsidemo.slice (CLI / Slot 4)',
    defaultDetail: 'Shared kernel cgroup cap (14 CPUs / 32 GB RAM); distinct Critic LLM reviews every unified diff.',
  },
  {
    id: '06',
    name: 'Referee',
    shortLabel: '06 Referee',
    x: 6,
    y: 162,
    w: 88,
    tier: 'a2_a4_evolution',
    role: 'Independent signed child-vs-parent qualification (A3)',
    defaultDetail: 'Scores reproduced child against parent across governed Roofline metrics & hard guards.',
  },
  {
    id: '07',
    name: 'Admit',
    shortLabel: '07 Admit',
    x: 4,
    y: 102,
    w: 84,
    tier: 'a2_a4_evolution',
    role: 'CCv2 library admission & next-gen intent dispatch (Slot 5)',
    defaultDetail: 'Admits verified capsule/planner revisions and dispatches next-round Factory runs under authority.',
  },
  {
    id: '08',
    name: 'Rollback',
    shortLabel: '08 Rollback',
    x: 8,
    y: 42,
    w: 88,
    tier: 'a2_a4_evolution',
    role: 'Post-promotion watch window & instant auto-rollback (A4)',
    defaultDetail: 'Monitors post-promotion regressions and automatically restores the last verified baseline.',
  },
];

export interface RsiProposalItem {
  key: string;
  kind: 'diagnosis' | 'fix';
  approval: string | null;
  runId: string | null;
  requestId: string | null;
  message: string;
  evidence: string[];
  status: string;
  canAct: boolean;
}

export interface RsiActivityItem {
  id: string;
  at: string;
  tag: string;
  agent: string;
  message: string;
  runId?: string | null;
}

export interface RsiHandoffRow {
  requestId: string;
  runId: string;
  receiptSha256: string;
  reportSha256: string;
  status: string;
  reason: string;
}

export interface RsiDeckModel {
  status: CapabilityStatus;
  source: string;
  degradedReason: string | null;
  operatorConfigured: boolean;
  autonomyLevel: string;
  autonomyIndex: number;
  mode: 'Manual' | 'Autonomous';
  modeVersion: string | null;
  started: boolean;
  orchestrationState: string;
  tokensTotal: number | null;
  tokensUsed: number | null;
  tokensRemaining: number | null;
  modelCalls: number | null;
  activeWorkers: number;
  pollingObservers: number;
  totalObservers: number;
  monitoredRuns: number;
  triageDecision: string;
  diagnosisDisposition: string;
  mapFilesCount: number | null;
  mapFindings: number | null;
  mapGaps: number | null;
  mapReadiness: Array<{ operation: string; level: string; status: string; reason: string }>;
  mapSampleFiles: Array<{ path: string; sha256: string }>;
  hostResourceSummary: string;
  handoffs: RsiHandoffRow[];
  pendingProposals: RsiProposalItem[];
  activityLogs: RsiActivityItem[];
  iteratorSlots: CockpitSlot[];
}

export function autonomyLevelToIndex(level: string): number {
  const m = /^A([0-4])$/i.exec(String(level || '').trim());
  return m ? Number(m[1]) : 0;
}

export function extractRsiDeckModel(snapshot: CockpitSnapshot | null): RsiDeckModel {
  const rsi = snapshot?.loops.rsi;
  const sum = (rsi?.summary ?? {}) as Record<string, unknown>;
  const raw = (rsi?.raw_status ?? {}) as Record<string, unknown>;
  const orch = (raw.orchestration && typeof raw.orchestration === 'object'
    ? raw.orchestration
    : {}) as Record<string, unknown>;
  const usage = (raw.usage && typeof raw.usage === 'object' ? raw.usage : {}) as Record<string, unknown>;
  const allowance = (usage.allowance && typeof usage.allowance === 'object'
    ? usage.allowance
    : {}) as Record<string, unknown>;
  const observe = (raw.observe && typeof raw.observe === 'object' ? raw.observe : {}) as Record<string, unknown>;
  const sources = (raw.sources && typeof raw.sources === 'object' ? raw.sources : {}) as Record<string, unknown>;
  const mapObj = (raw.map && typeof raw.map === 'object' ? raw.map : {}) as Record<string, unknown>;
  const opSources = (raw.operatorSources && typeof raw.operatorSources === 'object'
    ? raw.operatorSources
    : {}) as Record<string, unknown>;
  const opMap = (opSources.map && typeof opSources.map === 'object' ? opSources.map : {}) as Record<string, unknown>;
  const resources = (raw.resources && typeof raw.resources === 'object'
    ? raw.resources
    : {}) as Record<string, unknown>;

  const autonomyLevel = String(snapshot?.kpi.rsi.autonomy_level ?? sum.autonomy_level ?? 'A0');
  const rawMode = String(snapshot?.kpi.rsi.mode ?? sum.mode ?? 'Manual');
  const mode: 'Manual' | 'Autonomous' = rawMode === 'Autonomous' ? 'Autonomous' : 'Manual';
  const modeVersion =
    typeof sum.mode_version === 'string'
      ? sum.mode_version
      : typeof orch.modeVersion === 'string'
        ? orch.modeVersion
        : null;

  const tokensTotal =
    typeof sum.codex_tokens_total === 'number'
      ? sum.codex_tokens_total
      : typeof allowance.tokens === 'number'
        ? allowance.tokens
        : null;
  const tokensUsed =
    typeof sum.codex_tokens_used === 'number'
      ? sum.codex_tokens_used
      : typeof allowance.used === 'number'
        ? allowance.used
        : typeof usage.tokens === 'number'
          ? usage.tokens
          : null;
  const tokensRemaining =
    typeof snapshot?.kpi.rsi.codex_tokens_remaining === 'number'
      ? snapshot.kpi.rsi.codex_tokens_remaining
      : typeof sum.codex_tokens_remaining === 'number'
        ? sum.codex_tokens_remaining
        : null;

  // Normalize pending proposals from orchestration.pending, raw.pending_approvals, or diagnoses
  const pendingProposals: RsiProposalItem[] = [];
  const seenKeys = new Set<string>();
  const pushProposal = (item: Record<string, unknown>) => {
    const key = String(item.key ?? item.diagnosis_key ?? item.id ?? '');
    if (!key || seenKeys.has(key)) return;
    seenKeys.add(key);
    const approval = typeof item.approval === 'string' && /^[a-f0-9]{64}$/.test(item.approval) ? item.approval : null;
    const rawKind = String(item.kind ?? 'diagnosis').toLowerCase();
    const kind: 'diagnosis' | 'fix' = rawKind === 'fix' ? 'fix' : 'diagnosis';
    const evidence = Array.isArray(item.evidence)
      ? item.evidence.map((e) => (typeof e === 'string' ? e : String((e as Record<string, unknown>)?.sha256 ?? ''))).filter(Boolean)
      : item.report_sha256
        ? [String(item.report_sha256)]
        : [];
    pendingProposals.push({
      key,
      kind,
      approval,
      runId: item.runId ? String(item.runId) : item.run_id ? String(item.run_id) : null,
      requestId: item.requestId ? String(item.requestId) : item.request_id ? String(item.request_id) : null,
      message: String(item.message ?? item.summary ?? item.finding ?? 'Read-only diagnosis proposal awaiting operator review.'),
      evidence,
      status: String(item.status ?? 'pending'),
      canAct: Boolean(approval && rsi?.operator_configured && rsi?.status === 'live'),
    });
  };

  if (orch.pending && typeof orch.pending === 'object') {
    pushProposal(orch.pending as Record<string, unknown>);
  }
  for (const listCandidate of [raw.pending_approvals, raw.proposals]) {
    if (Array.isArray(listCandidate)) {
      for (const p of listCandidate) {
        if (p && typeof p === 'object') pushProposal(p as Record<string, unknown>);
      }
    }
  }
  for (const dg of rsi?.diagnoses ?? []) {
    const st = String(dg.status ?? 'pending').toLowerCase();
    if (st === 'pending' || st === 'awaiting_approval') {
      pushProposal(dg);
    }
  }

  // Normalize report handoffs
  const handoffs: RsiHandoffRow[] = (rsi?.report_handoffs ?? []).map((h, idx) => ({
    requestId: String(h.requestId ?? h.request_id ?? `handoff-${idx + 1}`),
    runId: String(h.runId ?? h.run_id ?? '—'),
    receiptSha256: String(h.receiptSha256 ?? h.receipt_sha256 ?? ''),
    reportSha256: String(h.reportSha256 ?? h.report_sha256 ?? ''),
    status: String(h.status ?? h.decision ?? h.state ?? 'observed'),
    reason: String(h.reason ?? ''),
  }));

  // Normalize activity logs from operatorEvents or orchestration.logs
  const activityLogs: RsiActivityItem[] = [];
  if (Array.isArray(raw.operatorEvents) && raw.operatorEvents.length > 0) {
    for (const ev of raw.operatorEvents.slice(0, 20)) {
      if (!ev || typeof ev !== 'object') continue;
      const obj = ev as Record<string, unknown>;
      activityLogs.push({
        id: String(obj.id ?? activityLogs.length),
        at: String(obj.at ?? ''),
        tag: String(obj.level ?? obj.stage ?? 'EVENT').toUpperCase(),
        agent: String(obj.agent ?? 'RSI'),
        message: String(obj.message ?? ''),
        runId: obj.runId ? String(obj.runId) : null,
      });
    }
  } else if (Array.isArray(orch.logs)) {
    for (const [idx, lg] of (orch.logs as unknown[]).slice(0, 20).entries()) {
      if (!lg || typeof lg !== 'object') continue;
      const obj = lg as Record<string, unknown>;
      activityLogs.push({
        id: `log-${idx}`,
        at: String(obj.at ?? ''),
        tag: String(obj.type ?? 'LOG').toUpperCase(),
        agent: 'Orchestrator',
        message: String(obj.message ?? ''),
      });
    }
  }

  const mapReadiness = Array.isArray(opMap.readiness)
    ? (opMap.readiness as Array<Record<string, unknown>>).map((r) => ({
        operation: String(r.operation ?? 'read_runs'),
        level: String(r.level ?? 'A1'),
        status: String(r.status ?? 'unknown'),
        reason: String(r.reason ?? ''),
      }))
    : [];

  const mapSampleFiles = Array.isArray(opMap.files)
    ? (opMap.files as Array<Record<string, unknown>>).slice(0, 10).map((f) => ({
        path: String(f.path ?? ''),
        sha256: String(f.sha256 ?? ''),
      }))
    : [];

  const hostResourceSummary = (() => {
    const cpu = typeof resources.cpu === 'number' ? `${resources.cpu.toFixed(0)}% CPU` : null;
    const mem =
      typeof resources.memory === 'number' && typeof resources.memoryLimit === 'number' && resources.memoryLimit > 0
        ? `${(resources.memory / 1024 ** 3).toFixed(1)}/${(resources.memoryLimit / 1024 ** 3).toFixed(0)} GB (rsidemo.slice)`
        : null;
    const parts = [cpu, mem].filter(Boolean);
    return parts.length > 0 ? parts.join(' · ') : 'rsidemo.slice (14 CPUs / 32 GB cap)';
  })();

  const iteratorSlots = (snapshot?.slots ?? []).filter(
    (s) => s.loop === 'rsi' || s.direction.includes('rsi'),
  );

  return {
    status: rsi?.status ?? 'degraded_offline',
    source: rsi?.source ?? 'none',
    degradedReason: rsi?.degraded_reason ?? null,
    operatorConfigured: Boolean(rsi?.operator_configured),
    autonomyLevel,
    autonomyIndex: autonomyLevelToIndex(autonomyLevel),
    mode,
    modeVersion,
    started: Boolean(sum.started ?? orch.started),
    orchestrationState: String(sum.orchestration_state ?? orch.state ?? (rsi?.status === 'live' ? 'Watching for diagnosis requests' : 'RSI daemon offline')),
    tokensTotal,
    tokensUsed,
    tokensRemaining,
    modelCalls: typeof sum.model_calls === 'number' ? sum.model_calls : typeof usage.modelCalls === 'number' ? usage.modelCalls : null,
    activeWorkers: typeof sum.active_workers === 'number' ? sum.active_workers : 0,
    pollingObservers: typeof sum.polling_observers === 'number' ? sum.polling_observers : Number(sources.polling ?? 0),
    totalObservers: typeof sum.total_observers === 'number' ? sum.total_observers : Number(sources.observers ?? 0),
    monitoredRuns: typeof sum.monitored_runs === 'number' ? sum.monitored_runs : Number(sources.monitoredRuns ?? 0),
    triageDecision: String(observe.decision ?? 'Decision unavailable'),
    diagnosisDisposition: String(observe.diagnosis ?? 'Waiting for verified Lab report or Observer nomination.'),
    mapFilesCount:
      typeof sum.map_files === 'number'
        ? sum.map_files
        : typeof mapObj.files === 'number'
          ? mapObj.files
          : mapSampleFiles.length || null,
    mapFindings: typeof mapObj.findings === 'number' ? mapObj.findings : null,
    mapGaps: typeof mapObj.gaps === 'number' ? mapObj.gaps : null,
    mapReadiness,
    mapSampleFiles,
    hostResourceSummary,
    handoffs,
    pendingProposals,
    activityLogs,
    iteratorSlots,
  };
}

export function buildOrchestrationReplyPayload(
  proposal: RsiProposalItem,
  decision: 'approve' | 'reject',
  modeVersion: string | null,
): Record<string, unknown> {
  return {
    action: 'reply',
    expected: modeVersion,
    key: proposal.key,
    kind: proposal.kind,
    approval: proposal.approval,
    text: decision,
  };
}

export function buildOrchestrationModePayload(params: {
  action: 'start' | 'mode';
  mode: 'Manual' | 'Autonomous';
  modeVersion: string | null;
  tokens?: number;
  days?: 1 | 7 | 30;
}): Record<string, unknown> {
  const payload: Record<string, unknown> = {
    action: params.action,
    expected: params.modeVersion,
    mode: params.mode,
    modeVersion: params.modeVersion ?? 'v1',
  };
  if (typeof params.tokens === 'number' && Number.isFinite(params.tokens)) {
    payload.tokens = Math.max(params.action === 'start' ? 1 : 0, Math.floor(params.tokens));
    payload.days = params.days ?? 7;
  }
  return payload;
}

/**
 * Build a read-only cryptographic artifact snapshot from real BFF snapshot data.
 */
export function buildCockpitArtifact(
  kind: CockpitArtifactKind,
  snapshot: CockpitSnapshot | null,
  point: LiveBenchmarkPoint | null,
  lineage: CockpitLineage | null,
): CockpitArtifactPayload {
  const genTag = point?.generation_label ?? lineage?.lineage_id ?? 'live-snapshot';
  const taskId = point?.task_id ?? lineage?.task_id ?? 'unassigned';
  const reqId = point?.lab_request_id ?? String((lineage?.lab_requests?.[0] as Record<string, unknown> | undefined)?.request_id ?? 'pending');
  const releaseDigest = point?.release_digest ?? String(lineage?.deliveries?.[0]?.release_digest ?? 'unsealed');
  const reportSha = point?.report_sha256 ?? String((lineage?.lab_requests?.[0] as Record<string, unknown> | undefined)?.report_sha256 ?? 'pending');

  switch (kind) {
    case 'intent_contract':
      return {
        kind,
        loopLabel: 'LOOP 1 · INTENT COMPILER SNAPSHOT',
        accentColor: '#2563eb',
        filename: `${lineage?.intent_run_id ?? 'intent'}-contract.json`,
        path: `factory-intent/${lineage?.intent_run_id ?? 'latest'}/intent.json`,
        schema: 'intent.contract/2',
        sha256: String((lineage?.intent as Record<string, unknown> | null)?.contract_sha256 ?? lineage?.intent_run_id ?? 'none'),
        content: JSON.stringify(
          lineage?.intent ?? snapshot?.loops.factory.intents?.[0] ?? { status: 'no_intent_recorded', task_id: taskId },
          null,
          2,
        ),
      };
    case 'plan_json':
      return {
        kind,
        loopLabel: 'LOOP 1 · PLANNER TASKGRAPH SNAPSHOT',
        accentColor: '#2563eb',
        filename: `${lineage?.plan_id ?? point?.plan_id ?? 'plan'}-graph.json`,
        path: `factory-planner/${lineage?.plan_id ?? point?.plan_id ?? 'latest'}/plan.json`,
        schema: 'factory.plan/1',
        sha256: String(lineage?.plan_id ?? point?.plan_id ?? 'none'),
        content: JSON.stringify(
          lineage?.plan ?? snapshot?.loops.factory.plans?.[0] ?? { status: 'no_plan_recorded', task_id: taskId },
          null,
          2,
        ),
      };
    case 'release_manifest':
      return {
        kind,
        loopLabel: 'LOOP 1 · SCHEDULER SEALED RELEASE',
        accentColor: '#2563eb',
        filename: `${point?.run_id ?? lineage?.scheduler_run_id ?? 'release'}-factory.release.json`,
        path: `factory-scheduler/${point?.run_id ?? lineage?.scheduler_run_id ?? 'latest'}/factory.release.json`,
        schema: 'factory.release/1',
        sha256: releaseDigest,
        content: JSON.stringify(
          {
            schema: 'factory.release/1',
            generation: genTag,
            task_id: taskId,
            run_id: point?.run_id ?? lineage?.scheduler_run_id ?? null,
            plan_id: point?.plan_id ?? lineage?.plan_id ?? null,
            intent_run_id: point?.intent_run_id ?? lineage?.intent_run_id ?? null,
            release_digest: releaseDigest,
            scheduler_run: lineage?.scheduler_run ?? null,
            deliveries: lineage?.deliveries ?? snapshot?.deliveries.slice(0, 5) ?? [],
          },
          null,
          2,
        ),
      };
    case 'lab_mailbox':
      return {
        kind,
        loopLabel: 'LOOP 2 · LAB MANAGER MAILBOX ENVELOPE',
        accentColor: '#059669',
        filename: `${reqId}-mailbox.json`,
        path: `lab-manager/mailbox/${reqId}/summary.json`,
        schema: 'factory.lab-mailbox-envelope/1',
        sha256: reportSha,
        content: JSON.stringify(
          lineage?.lab_requests?.[0] ??
            snapshot?.loops.lab.requests?.find((r) => r.request_id === reqId) ?? {
              request_id: reqId,
              status: snapshot?.loops.lab.status ?? 'degraded_offline',
              degraded_reason: snapshot?.loops.lab.degraded_reason ?? null,
            },
          null,
          2,
        ),
      };
    case 'lab_report':
      return {
        kind,
        loopLabel: 'REUSED LAB OUTPUT · VERIFIED REPORT',
        accentColor: '#059669',
        filename: `${reqId}-report.json`,
        path: `lab-manager/custody/${reqId}/report.json`,
        schema: 'factory.lab-report/1 (reused directly by Live Benchmarking)',
        sha256: reportSha,
        content: JSON.stringify(
          {
            schema: 'factory.lab-report/1',
            generation: genTag,
            lab_request_id: reqId,
            release_digest: releaseDigest,
            report_sha256: reportSha,
            measured: point?.measured ?? false,
            guard_passed: point?.guard_passed ?? null,
            composite_roofline_pct: point?.composite_pct ?? null,
            headroom_pct: point?.headroom_pct ?? null,
            dimensions: point?.dimensions ?? null,
            driver: point?.driver ?? null,
            lab_request: lineage?.lab_requests?.[0] ?? null,
          },
          null,
          2,
        ),
      };
    case 'rsi_observer':
      return {
        kind,
        loopLabel: 'LOOP 3 · RSI OBSERVER RO HANDOFF',
        accentColor: '#7c3aed',
        filename: `${reqId}-rsi-handoff.json`,
        path: `rsi/observer/handoffs/${reqId}.json`,
        schema: 'rsi.report-handoff/1',
        sha256: String((lineage?.rsi_handoffs?.[0] as Record<string, unknown> | undefined)?.receipt_sha256 ?? reportSha),
        content: JSON.stringify(
          lineage?.rsi_handoffs?.[0] ??
            snapshot?.loops.rsi.report_handoffs?.[0] ?? {
              status: snapshot?.loops.rsi.status ?? 'degraded_offline',
              degraded_reason: snapshot?.loops.rsi.degraded_reason ?? null,
              handoffs: [],
            },
          null,
          2,
        ),
      };
    case 'rsi_diagnosis':
      return {
        kind,
        loopLabel: 'LOOP 3 · RSI ORCHESTRATOR DIAGNOSIS',
        accentColor: '#7c3aed',
        filename: `${point?.rsi_driver?.diagnosis_key ?? 'rsi-diagnosis'}-proposal.json`,
        path: `rsi/orchestrator/diagnoses/${point?.rsi_driver?.diagnosis_key ?? 'latest'}.json`,
        schema: 'rsi.causal-diagnosis/1',
        sha256: reportSha,
        content: JSON.stringify(
          lineage?.diagnoses?.[0] ??
            snapshot?.loops.rsi.diagnoses?.[0] ?? {
              autonomy_level: snapshot?.kpi.rsi.autonomy_level ?? 'A0',
              mode: snapshot?.kpi.rsi.mode ?? 'Manual',
              pending_approvals: snapshot?.kpi.rsi.pending_approvals ?? 0,
              diagnoses: [],
            },
          null,
          2,
        ),
      };
    case 'rsi_iterator':
    default:
      return {
        kind: 'rsi_iterator',
        loopLabel: 'LOOP 3 · RSI ITERATOR & EVOLUTION SLOTS',
        accentColor: '#7c3aed',
        filename: 'rsi-iterator-contract.json',
        path: 'rsi/iterator/contract-slots.json',
        schema: 'factory.cockpit-slots/1',
        sha256: releaseDigest,
        content: JSON.stringify(
          {
            autonomy_level: snapshot?.kpi.rsi.autonomy_level ?? 'A0',
            future_links: lineage?.future_links ?? { child_intent_ids: [], admitted_cc_versions: [] },
            slots: (snapshot?.slots ?? []).filter((s) => s.loop === 'rsi' || s.direction.includes('rsi')),
          },
          null,
          2,
        ),
      };
  }
}
