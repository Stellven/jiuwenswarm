/**
 * Pure presentation & geometry model for the 3-Loop Cockpit (Overview + Live Benchmarking + Artifacts).
 * Kept DOM-free so every helper can be unit-tested directly with Node + esbuild.
 */
import type {
  BenchmarkDimensionKey,
  CapabilityStatus,
  CockpitLineage,
  CockpitSnapshot,
  LabRequestDetail,
  LabRequestSummary,
  LiveBenchmarkPoint,
} from './cockpitApi';

export type CockpitLoopTab = 'overview' | 'benchmark' | 'factory' | 'lab' | 'rsi';
export type LabSubTab = 'split' | 'manager' | 'agent' | 'reports';
export type LabQueueFilter = 'all' | 'active' | 'reported' | 'blocked';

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
