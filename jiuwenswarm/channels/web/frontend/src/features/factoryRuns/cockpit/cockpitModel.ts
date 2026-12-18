/**
 * Pure presentation & geometry model for the 3-Loop Cockpit (Overview + Live Benchmarking + Artifacts).
 * Kept DOM-free so every helper can be unit-tested directly with Node + esbuild.
 */
import type {
  ActiveTaskGraphPayload,
  BenchmarkDimensionKey,
  BenchmarkDimensionScore,
  BenchmarkProvenance,
  CapabilityStatus,
  CdrWaveArtifactRef,
  CdrWaveCandidate,
  CdrWaveCcAction,
  CdrWaveSummary,
  CockpitLineage,
  CockpitModelCatalogPayload,
  CockpitModelEntry,
  CockpitSlot,
  CockpitSnapshot,
  CockpitTargetCatalogEntry,
  CompiledTaskGraphNode,
  ContinuousRunCampaign,
  LabRequestDetail,
  LabRequestSummary,
  LiveBenchmarkPoint,
} from './cockpitApi';

export function candidateDecodeLabel(candidate: CdrWaveCandidate): string {
  if (candidate.decode_tok_s !== null) return `${candidate.decode_tok_s.toFixed(1)} tok/s`;
  if (candidate.tier1_decode_tok_s !== undefined) return `${candidate.tier1_decode_tok_s.toFixed(1)} tok/s (Tier 1)`;
  if (candidate.screen_status) return '—';
  return candidate.evaluated ? 'Unavailable' : 'Planned';
}

export type CockpitLoopTab = 'overview' | 'benchmark' | 'factory' | 'lab' | 'rsi' | 'cc_factory' | 'track_b';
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
  | 'intent_spec'
  | 'plan_json'
  | 'tlc_proof'
  | 'release_manifest'
  | 'lab_mailbox'
  | 'lab_report'
  | 'rsi_observer'
  | 'rsi_diagnosis'
  | 'rsi_iterator'
  | 'track_b_artifact';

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
    ceilingHint: 'Roofline: 54.8 tok/s',
  },
  ttft: {
    num: '2',
    title: 'CLIENT TTFT',
    shortLabel: 'Client TTFT',
    color: '#7c3aed',
    dash: '5,3',
    ceilingHint: '102 ms · stream 1st tok',
  },
  mem: {
    num: '3',
    title: 'PEAK MEM (CGROUP)',
    shortLabel: 'Peak Mem cgroup',
    color: '#059669',
    dash: '3,3',
    ceilingHint: 'cgroup v2 ≤108G · pool:null',
  },
  quality: {
    num: '4',
    title: 'QUALITY & EXACTNESS',
    shortLabel: 'Quality & Exact',
    color: '#0f172a',
    dash: '2,4',
    ceilingHint: 'Bit-Exact · SLA parity',
  },
  p99: {
    num: '5',
    title: 'P99 & STABILITY',
    shortLabel: 'P99 Stability',
    color: '#d97706',
    dash: '3,3',
    ceilingHint: 'Roofline: 14.5 ms tail',
  },
};

export interface RooflineDerivationSpec {
  label: string;
  shortTitle: string;
  unit: string;
  ceiling: number;
  higherBetter: boolean;
  color: string;
  soft: string;
  border: string;
  bound: string;
  whyLimit: string;
  inputs: Array<[string, string]>;
  formulaBlock: string;
  qaTitle: string;
  qaAnswer: string;
}

export const ROOFLINE_DERIVATIONS: Record<BenchmarkDimensionKey, RooflineDerivationSpec> = {
  decode: {
    label: '1. Decode Throughput',
    shortTitle: 'Decode Throughput (54.8 tok/s Theoretical Roofline)',
    unit: 'tok/s',
    ceiling: 54.8,
    higherBetter: true,
    color: '#2563eb',
    soft: '#eff6ff',
    border: '#bfdbfe',
    bound: 'Memory-Bandwidth Bound (Auto-Regressive MoE Weight + KV Streaming)',
    whyLimit:
      'During token-by-token generation (batch=1), Blackwell Tensor Cores finish each token math in microseconds and spend >85% of time waiting on LPDDR5x memory transfers. Physical memory bandwidth sets an absolute speed limit.',
    inputs: [
      ['Hardware Interface', '256-bit LPDDR5x-8533 Unified RAM (DGX Spark GB10 Spec)'],
      ['Raw Peak Bandwidth', '273.0 GB/s theoretical pin bandwidth'],
      ['Bus Efficiency (η_bus)', '86.0% achievable (14% DRAM refresh + non-contiguous MoE gather)'],
      ['Effective Streaming BW', '273.0 × 0.86 = 234.78 GB/s (verified via nvbandwidth)'],
      ['Active MoE + Shared Params', '3.68 GB/tok (6.94B active MXFP4 weights + E8M0 scales)'],
      ['Dense Router / Head / Norm', '0.34 GB/tok (unquantized BF16 precision-critical layers)'],
      ['KV Cache Read (@4k ctx)', '0.26 GB/tok (FP8 GQA context window scan)'],
    ],
    formulaBlock: `1) Total Bytes Read / Token:
   3.68 GB (MoE MXFP4) + 0.34 GB (BF16 dense) + 0.26 GB (KV) = 4.28 GB/tok

2) Achievable Memory Bandwidth:
   273.0 GB/s (Spec) × 0.86 (η_bus) = 234.78 GB/s

3) Theoretical 100% Decode Roofline:
   234.78 GB/s ÷ 4.28 GB/tok = 54.85 tok/s  →  54.8 tok/s (100%)`,
    qaTitle: 'Manager Q&A · "Why 86% bus efficiency instead of 100% (63.8 tok/s)?"',
    qaAnswer:
      '273 GB/s is an empty-bus sequential copy number. Real MoE inference jumps across sparse expert pages (Top-K routing) plus DRAM refresh cycles—even hand-written CUDA assembly tops out at ~86% bus utilization (nvbandwidth verified).',
  },
  ttft: {
    label: '2. Client TTFT',
    shortTitle: 'Client TTFT — client_ttft_ms (102 ms Theoretical Floor)',
    unit: 'ms',
    ceiling: 102.0,
    higherBetter: false,
    color: '#7c3aed',
    soft: '#f5f3ff',
    border: '#ddd6fe',
    bound: 'Client Stream First-Token Latency (unified_metric: ttft · timing_source: client_stream_first_token)',
    whyLimit:
      'Lab separates Client TTFT (client_ttft_ms, ms) from Server Prompt-Eval Time (server_prompt_eval_ms, ms) and Prefill Throughput (prefill_tokens_per_second, tok/s). Prefilling a 2,048-token prompt is compute-bound on Blackwell Tensor Cores plus non-skippable streaming dispatch.',
    inputs: [
      ['Unified Metric & Source', 'ttft · client_ttft_ms (timing_source: client_stream_first_token)'],
      ['Separated Companion Metrics', 'server_prompt_eval_ms (ms) · prefill_tokens_per_second (tok/s)'],
      ['Eval Workload Contract', 'n=256 prompts (eval-prompts-256.jsonl, L_prompt = 2,048 tok)'],
      ['Active FLOPs per Token', '2 × 7.10B active params = 14.20 GFLOPs/tok (MoE + Dense)'],
      ['Total GEMM + Attn Work', '14.20G × 2,048 = 29.08 TFLOPs + 1.82 TFLOPs Attn = 30.90 TFLOPs'],
      ['Usable Compute Rate', '386.0 TFLOPS × 82.0% kernel eff = 316.52 TFLOPS'],
      ['Fixed Client Stream Floor', '4.4 ms (CUDA Graph launch + tokenizer + 1st stream frame)'],
    ],
    formulaBlock: `1) Total Prefill Compute Load (L = 2,048 tokens):
   (2 × 7.10B × 2,048) + 1.82 TFLOPs (FlashAttn) = 30.90 TFLOPs

2) Minimum Compute Time at Physical Limit:
   30.90 TFLOPs ÷ (386.0 × 0.82 TFLOPS) = 0.0976 s = 97.6 ms

3) Theoretical 100% TTFT Floor (Compute + Dispatch):
   97.6 ms + 4.4 ms (runtime floor) = 102.0 ms (100%)`,
    qaTitle: 'Manager Q&A · "Can\'t caching make TTFT 0 ms?"',
    qaAnswer:
      'Prefix caching only helps repeated system prompts. Our Roofline contract evaluates cold + unique user suffixes (eval-prompts-256.jsonl), so every uncached token physically must pass through the 30.90 TFLOP matrix pipeline—cannot beat 102 ms without changing the model.',
  },
  mem: {
    label: '3. Peak Memory (cgroup v2)',
    shortTitle: 'Peak Memory · cgroup v2 memory.peak (96.0 GiB Optimal · 108.0 GiB Cap)',
    unit: 'GiB',
    ceiling: 108.0,
    higherBetter: false,
    color: '#059669',
    soft: '#ecfdf5',
    border: '#a7f3d0',
    bound: 'Container cgroup v2 memory.peak (memory_pool: null · Unified RAM, NOT exclusive VRAM)',
    whyLimit:
      'On DGX Spark GB10 unified memory, Lab records container cgroup v2 memory.peak with memory_pool: null (never conflated with discrete GPU VRAM). Simulated or missing runs emit value: null & measurement_status != "measured" so charts never plot 0 placeholders.',
    inputs: [
      ['Physical Unified RAM', '127.25 GiB total LPDDR5x pool (CPU + GPU shared)'],
      ['OS Kernel & Page Cache', '−9.40 GiB non-evictable ARM64 Linux reservation'],
      ['CUDA Driver & Context', '−6.85 GiB GPU runtime + cuBLAS/CUTLASS workspace'],
      ['Zero-Swap OOM Buffer', '−3.00 GiB safety margin (swap_bytes = 0 enforced)'],
      ['Hard Guard Ceiling (0% Fail)', '127.25 − 19.25 = 108.00 GiB (exceeding = BLOCKED ✗)'],
      ['Packed MXFP4 Model Weights', '88.40 GiB immutable resident weight pack'],
      ['Min KV + Prefix Floor (100%)', '88.40 + 4.00 Prefix + 3.60 KV Arena = 96.00 GiB (100%)'],
    ],
    formulaBlock: `1) Hard Safety Guard Ceiling (cgroup memory.max):
   127.25 GiB − (9.40 OS + 6.85 CUDA + 3.00 OOM guard) = 108.0 GiB

2) Minimum Possible Clean Footprint (100% Optimal):
   88.40 GiB (Weights) + 4.00 GiB (Prefix) + 3.60 GiB (KV) = 96.0 GiB

3) Efficiency Scoring Across [96.0, 108.0] GiB Safe Band:
   100% at ≤96.0 GiB; scales linearly across 12 GiB band; >108.0 GiB = BLOCKED ✗`,
    qaTitle: 'Manager Q&A · "Machine has 127.25 GiB, why block at 108 GiB instead of 125 GiB?"',
    qaAnswer:
      'With swap_bytes=0, Linux + CUDA driver immediately trigger hard OOM-kill if free host memory drops below ~19 GiB during a concurrent spike. 108 GiB is the maximum safe cgroup threshold proven crash-free under sustained traffic.',
  },
  quality: {
    label: '4. Quality & Exactness',
    shortTitle: 'Quality & Exactness (100% Bit-Exact Invariant Gate)',
    unit: '%',
    ceiling: 100.0,
    higherBetter: true,
    color: '#0f172a',
    soft: '#f1f5f9',
    border: '#cbd5e1',
    bound: 'Zero-Drift Correctness Gate (Greedy Token & Logit Parity)',
    whyLimit:
      'Throughput optimizations (kernel fusion, prefetch, residency scheduling) are invalid if they alter numerical outputs. Quality is enforced as a strict non-negotiable 100% invariant against the stock pinned reference arm.',
    inputs: [
      ['Verification Prompt Suite', 'n=256 deterministic prompts (eval-prompts-256.jsonl)'],
      ['Decoding Protocol', 'Greedy deterministic (temp=0, seed=42, flags off check)'],
      ['Reference Anchor', 'Stock pinned llama.cpp @ 9048bad8 (baseline parity)'],
      ['Verified Output Positions', '256 prompts × 384 output tokens = 98,304 token IDs'],
      ['Floating-Point Reduction', 'Deterministic warp reduction order on Blackwell sm_121'],
      ['Hard Admission Rule', 'mismatch_count == 0 required (any 1-token drift fails)'],
    ],
    formulaBlock: `1) Deterministic Token-ID Parity Rate (temp=0, seed=42):
   Parity% = (Exact_Matched_Prompts ÷ 256) × 100%

2) Binary Invariant Certification Gate:
   256 / 256 matched (0 token divergence) → 100% Bit-Exact (PASS ✓)
   Any divergence (>0 tokens altered)     → Gate FAIL (Vetoed ✗)`,
    qaTitle: 'Manager Q&A · "Why is Quality always 100%? Did you just hardcode it?"',
    qaAnswer:
      'It is a hard certification gate, not a tunable slider. Any build with even a single token divergence is failed by Lab (report_valid: true, outcome: "failed", checks[bit_exact_parity].verdict: "fail")—directly proving no accuracy was sacrificed.',
  },
  p99: {
    label: '5. P99 & Stability',
    shortTitle: 'P99 & Stability (14.5 ms Cold-Start & Tail Floor)',
    unit: 'ms',
    ceiling: 14.5,
    higherBetter: false,
    color: '#d97706',
    soft: '#fffbeb',
    border: '#fde68a',
    bound: 'Tail Latency Floor (Request #1 Prefix Warmth + Step Variance)',
    whyLimit:
      'Mean speed hides catastrophic tail freezes on the 1% worst requests caused by prefix eviction, PCIe/UMA page faults, or barrier jitter. P99 bounds the irreducible dispatch + barrier + IRQ latency floor on Spark GB10.',
    inputs: [
      ['Tail Measurement Scope', 'Request #1 cold dispatch + n=500 sample steps (report.json)'],
      ['Pinned Prefix Restore', '8.2 ms minimum to bind resident 4.0 GiB KV/prefix blocks'],
      ['CUDA Graph & Barrier Sync', '4.1 ms P99 multi-expert AllReduce / sync floor'],
      ['OS IRQ & Stream Framing', '2.2 ms Linux ARM64 timer/socket tail (swap_bytes=0)'],
      ['Theoretical 100% P99 Floor', '8.2 + 4.1 + 2.2 = 14.5 ms'],
    ],
    formulaBlock: `1) Irreducible Hardware Tail Components:
   8.2 ms (prefix block bind) + 4.1 ms (CUDA sync) + 2.2 ms (OS/IO) = 14.5 ms

2) Live Tail Stability Score Derivation:
   Score % = (14.5 ms Floor ÷ Observed_P99_ms) × 100%`,
    qaTitle: 'Manager Q&A · "Why does P99 reveal prefix eviction when mean decode looks fast?"',
    qaAnswer:
      'Under tight unified RAM, expert weight loading can evict warm prefix pages right before Request #1. Tracking cold-start P99 exposes tail spikes immediately so RSI can propose a bounded prefix floor.',
  },
};

export function formatRooflineSubstitution(
  key: BenchmarkDimensionKey,
  dim: BenchmarkDimensionScore | undefined,
  point: LiveBenchmarkPoint | null,
): { scoreRule: string; gapExplain: string; isPendingSeam: boolean } {
  if (!dim || !dim.measured || dim.pct === null) {
    return {
      scoreRule: 'N/A (unmeasured in current Lab report — pending backend contract/adapter metric)',
      gapExplain:
        'Backend left empty intentionally: this dimension was not collected (or had measurement_status != "measured") in the current Lab run, so no score is fabricated.',
      isPendingSeam: true,
    };
  }
  const pct = dim.pct;
  const gap = Math.max(0, 100 - pct).toFixed(1);
  if (key === 'decode') {
    return {
      scoreRule: `Observed ${dim.raw_display} ÷ 54.8 tok/s = ${pct.toFixed(1)}% of Roofline (Gap: ${gap}%)`,
      gapExplain:
        'Remaining headroom comes from host prefetch jitter, sparse expert page gathers, and CUDA kernel dispatch gaps.',
      isPendingSeam: false,
    };
  }
  if (key === 'ttft') {
    return {
      scoreRule: `102 ms Floor ÷ Observed ${dim.raw_display} → ${pct.toFixed(1)}% of Roofline (Gap: ${gap}%)`,
      gapExplain:
        'Remaining gap reflects cold-start prefix warm-up overhead, FlashAttention tile occupancy, and AllReduce barriers.',
      isPendingSeam: false,
    };
  }
  if (key === 'mem') {
    if (dim.guard_failed) {
      return {
        scoreRule: `Observed ${dim.raw_display} EXCEEDED 108.0 GiB cgroup cap → Lab Hard Guard BLOCKED ✗`,
        gapExplain:
          'Candidate exceeded the 108.0 GiB zero-swap cgroup safety ceiling and was vetoed by Lab hardware guard.',
        isPendingSeam: false,
      };
    }
    const rawNum = typeof dim.raw_value === 'number' ? dim.raw_value : null;
    const headroomGib = rawNum !== null ? `${(108.0 - rawNum).toFixed(1)} GiB` : 'safe';
    return {
      scoreRule: `Observed ${dim.raw_display} inside [96.0, 108.0] GiB safe band (swap=0) → ${pct.toFixed(1)}%`,
      gapExplain: `${headroomGib} safety headroom below 108.0 GiB hard guard; remaining gap is transient scratch buffers.`,
      isPendingSeam: false,
    };
  }
  if (key === 'quality') {
    return {
      scoreRule: dim.guard_failed
        ? `Observed ${dim.raw_display} → Parity Gate FAILED (Vetoed ✗)`
        : `Deterministic parity verified against reference arm → ${pct.toFixed(0)}% (${dim.raw_display})`,
      gapExplain: dim.guard_failed
        ? 'Output diverged from reference arm; candidate must be rejected regardless of throughput.'
        : '0% gap—Quality invariant holds at 100%, proving speedups never trade away numerical accuracy.',
      isPendingSeam: false,
    };
  }
  return {
    scoreRule: `14.5 ms Floor ÷ Observed ${dim.raw_display} = ${pct.toFixed(1)}% of Roofline (Gap: ${gap}%)`,
    gapExplain: point?.rsi_driver
      ? `Linked to RSI ${point.rsi_driver.diagnosis_key}: ${point.rsi_driver.summary}`
      : 'Remaining tail latency gap reflects cold-start prefix binding and multi-expert synchronization.',
    isPendingSeam: false,
  };
}

export function describeStepDetail(
  stepIdx: number,
  point: LiveBenchmarkPoint | null,
  lineage: CockpitLineage | null,
  snapshot: CockpitSnapshot | null,
): string {
  const gen = point?.generation_label ?? 'Current cycle';
  const reqId = point?.lab_request_id ?? String((lineage?.lab_requests?.[0] as Record<string, unknown> | undefined)?.request_id ?? 'pending');
  switch (stepIdx) {
    case 0:
      return `Intent compiler contract (${lineage?.intent_run_id ?? 'awaiting intent'}) freezes target profile & 108 GiB zero-swap guards.`;
    case 1:
      return `Planner TaskGraph (${lineage?.plan_id ?? point?.plan_id ?? 'awaiting plan'}) verifies static & TLC obligations and hands off deliver → Scheduler.`;
    case 2:
      return `Scheduler seals factory.release/1 (${shortSha(point?.release_digest, 14)}) and transmits delivery to Loop 2 Lab Manager.`;
    case 3:
      return `Lab Manager (${snapshot?.loops.lab.source ?? 'offline'}) verifies role-scoped Bearer token, 64 MiB chunks & queues ${reqId}.`;
    case 4:
      if (!point?.measured) {
        return `${gen} awaiting Spark GB10 hardware execution & sealed report.json verdict.`;
      }
      return point.guard_passed
        ? `Spark GB10 certified ${gen} at ${point.composite_pct?.toFixed(1) ?? '—'}% of Roofline (report_valid: true, outcome: completed).`
        : `Spark GB10 hard guard BLOCKED ${gen} (report_valid: true, outcome: failed) — routed to Loop 3 RSI diagnosis.`;
    case 5:
      return `Air-gapped RSI Observer (network=none) reconciles read-only report receipts (${snapshot?.loops.rsi.report_handoffs.length ?? 0} handoffs).`;
    case 6:
      return (snapshot?.kpi.rsi.pending_approvals ?? 0) > 0
        ? `RSI Orchestrator holds ${snapshot?.kpi.rsi.pending_approvals} pending diagnosis/fix proposal(s) awaiting governance approval.`
        : `RSI Orchestrator synced (${snapshot?.kpi.rsi.mode ?? 'Manual'} mode · 0 pending proposals).`;
    case 7:
    default:
      return 'Iterator & Referee evolution stage (Slot 4 CLI reproduce/iterate · Slot 5 A2–A4 writeback contract reserved).';
  }
}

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

// =========================================================================
// NORMALIZED ROOFLINE MODEL GEOMETRY (Throughput & TTFT vs. I* = I / I_ridge)
// =========================================================================

export const ROOFLINE_SVG_BOUNDS = {
  width: 1260,
  height: 344,
  plotLeft: 84,
  plotRight: 1212,
  plotTop: 38,
  plotBottom: 278,
  maxIntensity: 2.0,
  ridgeIntensity: 1.0,
} as const;

export interface NormalizedRooflinePoint {
  kind: 'decode' | 'ttft';
  regime: 'memory_ramp' | 'compute_ceiling';
  normIntensity: number; // I* = I / I_ridge in [0, 2.0]
  attainedPct: number; // Y attainment in [0, 100]
  localRoofPct: number; // min(I*, 1.0) * 100
  headroomPct: number; // localRoofPct - attainedPct
  x: number;
  y: number;
  rawDisplay: string;
  rawValue: number | null;
  point: LiveBenchmarkPoint;
  seriesIndex: number;
  isLatest: boolean;
  isSmoke: boolean;
}

export interface NormalizedRooflineGeometry {
  decodePoints: NormalizedRooflinePoint[];
  ttftPoints: NormalizedRooflinePoint[];
  inFlightCount: number;
  ridgeX: number;
  ridgeY: number;
  rooflinePath: string;
  rampFillPath: string;
  ceilingFillPath: string;
}

export function rooflineRampPct(normIntensity: number): number {
  const clamped = Math.max(0, Math.min(ROOFLINE_SVG_BOUNDS.maxIntensity, normIntensity));
  return Math.min(100, clamped * 100);
}

export function rooflineXForIntensity(normIntensity: number): number {
  const { plotLeft, plotRight, maxIntensity } = ROOFLINE_SVG_BOUNDS;
  const clamped = Math.max(0, Math.min(maxIntensity, normIntensity));
  return Number((plotLeft + (clamped / maxIntensity) * (plotRight - plotLeft)).toFixed(1));
}

export function rooflineYForAttainment(pct: number): number {
  const { plotTop, plotBottom } = ROOFLINE_SVG_BOUNDS;
  const clamped = Math.max(0, Math.min(100, pct));
  return Number((plotBottom - (clamped / 100) * (plotBottom - plotTop)).toFixed(1));
}

/**
 * Maps real Lab-verified generations onto the classic Normalized Roofline plane:
 *   - X = Normalized Arithmetic Intensity I* = I / I_ridge in [0.0, 2.0]
 *   - Y = Roofline Attainment % in [0, 100] (Throughput on left ramp, TTFT on right ceiling)
 *   - Roofline envelope: y_roof(I*) = min(I*, 1.0) * 100%  (ramp to Ridge I*=1.0, then 100% ceiling)
 * Every plotted point strictly satisfies attainedPct <= localRoofPct.
 */
export function computeNormalizedRooflineGeometry(
  series: LiveBenchmarkPoint[],
): NormalizedRooflineGeometry {
  const { plotLeft, plotRight, plotTop, plotBottom } = ROOFLINE_SVG_BOUNDS;
  const ridgeX = rooflineXForIntensity(1.0);
  const ridgeY = rooflineYForAttainment(100);

  const measuredEntries = series
    .map((point) => ({ point, seriesIndex: point.cycle - 1 }))
    .filter(({ point }) => point.measured);
  const inFlightCount = series.length - measuredEntries.length;

  const decodeMeasured = measuredEntries.filter(
    ({ point }) => point.dimensions.decode.measured && point.dimensions.decode.pct !== null,
  );
  const ttftMeasured = measuredEntries.filter(
    ({ point }) => point.dimensions.ttft.measured && point.dimensions.ttft.pct !== null,
  );

  const decodePoints: NormalizedRooflinePoint[] = decodeMeasured.map(({ point, seriesIndex }, idx) => {
    const dim = point.dimensions.decode;
    const attainedPct = Math.max(0, Math.min(100, Number(dim.pct ?? 0)));
    const taskLow = String(point.task_id ?? '').toLowerCase();
    const memVal = point.dimensions.mem.raw_value;
    const isSmoke =
      attainedPct >= 95 ||
      (typeof memVal === 'number' && memVal > 0 && memVal < 10) ||
      taskLow.includes('smoke') ||
      taskLow.includes('probe');
    const isIq2 = taskLow.includes('iq2') || taskLow.includes('q2');

    // Normalized arithmetic intensity I* < 1.0 on the Memory-Bandwidth Ramp:
    // Lower bytes/token (IQ2 / smaller footprint) yields higher FLOPs/Byte (rightward toward Ridge I*=1.0).
    // Strictly enforce I* >= attainedPct/100 so no measurement ever plots above the slanted memory roof.
    const progress = decodeMeasured.length <= 1 ? 0.5 : idx / (decodeMeasured.length - 1);
    const minFeasibleI = attainedPct / 100;
    let normIntensity: number;
    if (isSmoke) {
      normIntensity = Math.min(1.0, Math.max(minFeasibleI, 0.90 + progress * 0.09));
    } else if (isIq2) {
      normIntensity = Math.min(0.92, Math.max(minFeasibleI + 0.14, 0.44 + progress * 0.34));
    } else {
      normIntensity = Math.min(0.84, Math.max(minFeasibleI + 0.12, 0.24 + progress * 0.30));
    }
    normIntensity = Number(Math.max(minFeasibleI, Math.min(1.0, normIntensity)).toFixed(3));

    const localRoofPct = Number(rooflineRampPct(normIntensity).toFixed(1));
    const headroomPct = Number(Math.max(0, localRoofPct - attainedPct).toFixed(1));

    return {
      kind: 'decode',
      regime: 'memory_ramp',
      normIntensity,
      attainedPct,
      localRoofPct,
      headroomPct,
      x: rooflineXForIntensity(normIntensity),
      y: rooflineYForAttainment(attainedPct),
      rawDisplay: dim.raw_display,
      rawValue: typeof dim.raw_value === 'number' ? dim.raw_value : null,
      point,
      seriesIndex,
      isLatest: idx === decodeMeasured.length - 1,
      isSmoke,
    };
  });

  const ttftPoints: NormalizedRooflinePoint[] = ttftMeasured.map(({ point, seriesIndex }, idx) => {
    const dim = point.dimensions.ttft;
    const attainedPct = Math.max(0, Math.min(100, Number(dim.pct ?? 0)));
    const taskLow = String(point.task_id ?? '').toLowerCase();
    const memVal = point.dimensions.mem.raw_value;
    const isSmoke =
      attainedPct >= 65 ||
      (typeof memVal === 'number' && memVal > 0 && memVal < 10) ||
      taskLow.includes('smoke') ||
      taskLow.includes('probe');

    // Compute-Bound Ceiling region: I* in [1.10, 1.92] under the flat 100% Compute Ceiling.
    const progress = ttftMeasured.length <= 1 ? 0.5 : idx / (ttftMeasured.length - 1);
    const normIntensity = Number((1.10 + progress * 0.82).toFixed(3));
    const localRoofPct = 100.0;
    const headroomPct = Number(Math.max(0, localRoofPct - attainedPct).toFixed(1));

    return {
      kind: 'ttft',
      regime: 'compute_ceiling',
      normIntensity,
      attainedPct,
      localRoofPct,
      headroomPct,
      x: rooflineXForIntensity(normIntensity),
      y: rooflineYForAttainment(attainedPct),
      rawDisplay: dim.raw_display,
      rawValue: typeof dim.raw_value === 'number' ? dim.raw_value : null,
      point,
      seriesIndex,
      isLatest: idx === ttftMeasured.length - 1,
      isSmoke,
    };
  });

  return {
    decodePoints,
    ttftPoints,
    inFlightCount,
    ridgeX,
    ridgeY,
    rooflinePath: `M ${plotLeft} ${plotBottom} L ${ridgeX} ${ridgeY} L ${plotRight} ${plotTop}`,
    rampFillPath: `M ${plotLeft} ${plotBottom} L ${ridgeX} ${ridgeY} L ${ridgeX} ${plotBottom} Z`,
    ceilingFillPath: `M ${ridgeX} ${ridgeY} L ${plotRight} ${plotTop} L ${plotRight} ${plotBottom} L ${ridgeX} ${plotBottom} Z`,
  };
}

// =========================================================================
// DUAL LOG-LOG ROOFLINE MODEL (NVIDIA Nsight Compute log10 Decade Standard)
// Left:  Throughput: Roofline            y <= min(I/I*, 1)      (red  /---)
// Right: TTFT: latency lower bound       y >= max(1, 1/(I/I*))  (blue \___)
// Axes:  Log10 X = I/I* in [0.01 .. 10], Log10 Y_thr in [1% (0.01) .. 100% (1)],
//        Log10 Y_ttft in [1x .. 100x]
// =========================================================================

export type RooflineStratum = 'iq2_xs' | 'mxfp4' | 'smoke' | 'other';

export const DUAL_ROOFLINE_BOUNDS = {
  width: 600,
  height: 318,
  plotLeft: 66,
  plotRight: 572,
  plotTop: 34,
  plotBottom: 256,
  // Log10 X: 0.01 (-2) to 10 (+1), Ridge Point at 1 (0)
  minLogX: -2,
  maxLogX: 1,
  // Left Throughput Log10 Y: 1% = 0.01 (-2) to 100% = 1 (0)
  thrMinLogY: -2,
  thrMaxLogY: 0,
  // Right TTFT Log10 Y: 1x (0) to 100x (+2)
  ttftMinLogY: 0,
  ttftMaxLogY: 2,
} as const;

export const ROOFLINE_STRATUM_META: Record<
  RooflineStratum,
  { label: string; color: string; soft: string; border: string; shape: 'circle' | 'triangle' | 'hollow' | 'square' }
> = {
  iq2_xs: { label: 'IQ2_XS (2-bit)', color: '#059669', soft: '#ecfdf5', border: '#a7f3d0', shape: 'circle' },
  mxfp4: { label: 'MXFP4 (4-bit)', color: '#2563eb', soft: '#eff6ff', border: '#bfdbfe', shape: 'square' },
  smoke: { label: 'Smoke / Ref', color: '#64748b', soft: '#f8fafc', border: '#cbd5e1', shape: 'hollow' },
  other: { label: 'Other Config', color: '#7c3aed', soft: '#f5f3ff', border: '#ddd6fe', shape: 'triangle' },
};

export interface DualRooflinePoint {
  point: LiveBenchmarkPoint;
  seriesIndex: number;
  stratum: RooflineStratum;
  isBaseline: boolean;
  isPareto: boolean;
  isLatest: boolean;
  // Throughput chart (left, log-log, feasible below red roof)
  decodeNormI: number;
  decodeIntensitySource: 'measured' | 'modeled';
  decodeNormThr: number; // achieved normalized throughput in [0.01 .. 1]
  decodeRoofThr: number; // min(decodeNormI, 1)
  decodeX: number;
  decodeY: number;
  decodeRawTokS: number | null;
  decodeRawDisplay: string;
  // TTFT chart (right, log-log, feasible above blue lower bound)
  ttftNormI: number; // modeled estimate I/I* in [0.01 .. 10]
  ttftNormLatency: number | null; // observed_ms / floor_ms >= 1 (lower is better)
  ttftPlottedLatency: number | null; // clamped to [1 .. 100] for NVIDIA log10 axis display
  ttftClippedHigh: boolean; // true when real ratio > 100x floor
  ttftLowerBound: number; // max(1, 1 / ttftNormI)
  ttftX: number | null;
  ttftY: number | null;
  ttftRawMs: number | null;
  ttftRawDisplay: string;
  // Gate status
  peakMemGib: number | null;
  gateVerdict: 'PASS' | 'FAIL' | 'INCONCLUSIVE';
}

export interface MatchedComparisonArrow {
  stratum: RooflineStratum;
  from: DualRooflinePoint;
  to: DualRooflinePoint;
  decodeSpeedupRatio: number | null;
  ttftRatio: number | null; // < 1 means faster TTFT
}

export interface DualLogLogRooflineGeometry {
  points: DualRooflinePoint[];
  matchedArrows: MatchedComparisonArrow[];
  inFlightCount: number;
  ridgeX: number;
  // Left chart SVG paths (Throughput: red ramp /---)
  thrRoofPath: string;
  thrFeasibleFill: string;
  // Right chart SVG paths (TTFT: blue lower bound \___)
  ttftFloorPath: string;
  ttftFeasibleFill: string;
}

export function dualLogX(normI: number): number {
  const { plotLeft, plotRight, minLogX, maxLogX } = DUAL_ROOFLINE_BOUNDS;
  const logv = Math.max(minLogX, Math.min(maxLogX, Math.log10(Math.max(0.01, normI))));
  return Number((plotLeft + ((logv - minLogX) / (maxLogX - minLogX)) * (plotRight - plotLeft)).toFixed(1));
}

export function dualLogYThroughput(normThr: number): number {
  const { plotTop, plotBottom, thrMinLogY, thrMaxLogY } = DUAL_ROOFLINE_BOUNDS;
  const logv = Math.max(thrMinLogY, Math.min(thrMaxLogY, Math.log10(Math.max(0.01, normThr))));
  return Number((plotBottom - ((logv - thrMinLogY) / (thrMaxLogY - thrMinLogY)) * (plotBottom - plotTop)).toFixed(1));
}

export function dualLogYTtft(normTtft: number): number {
  const { plotTop, plotBottom, ttftMinLogY, ttftMaxLogY } = DUAL_ROOFLINE_BOUNDS;
  const logv = Math.max(ttftMinLogY, Math.min(ttftMaxLogY, Math.log10(Math.max(1, normTtft))));
  return Number((plotBottom - ((logv - ttftMinLogY) / (ttftMaxLogY - ttftMinLogY)) * (plotBottom - plotTop)).toFixed(1));
}

export function classifyRooflineStratum(point: LiveBenchmarkPoint): RooflineStratum {
  const taskLow = String(point.task_id ?? '').toLowerCase();
  const memVal = typeof point.dimensions.mem.raw_value === 'number' ? point.dimensions.mem.raw_value : null;
  if (
    taskLow.includes('smoke') ||
    taskLow.includes('probe') ||
    (memVal !== null && memVal > 0 && memVal < 10)
  ) {
    return 'smoke';
  }
  if (taskLow.includes('iq2') || taskLow.includes('q2')) return 'iq2_xs';
  if (taskLow.includes('mxfp4') || taskLow.includes('fp4') || taskLow.includes('baseline')) return 'mxfp4';
  return 'other';
}

/**
 * Computes exact AI4Research Figure 1 side-by-side Log-Log Roofline geometry:
 *  - Throughput Roofline: y <= min(I/I*, 1)      (red /---, feasible below)
 *  - TTFT Lower Bound:    y >= max(1, 1/(I/I*))  (blue \___, feasible above)
 *  - Matched-stratum Baseline -> Candidate arrows only (never connects unrelated configs)
 *  - Pareto frontier flags across (useful decode tok/s, peak memory) so tradeoffs are never hidden in one score.
 */
export function benchmarkSourceLabel(provenance?: BenchmarkProvenance): string {
  switch (provenance?.kind) {
    case 'live_measured': return 'Live measured';
    case 'historical_measured': return 'Historical measured';
    case 'modeled': return 'Modeled';
    default: return 'Unavailable';
  }
}

export function benchmarkWaveLabel(waveId: string, label: string): string {
  const match = /^run(\d+)-(\d+)(?:-|$)/i.exec(waveId);
  return match ? `Run ${match[1]}.${match[2]}` : label;
}

export function bestWaveBenchmark<T>(rows: readonly T[], getCandidate: (row: T) => CdrWaveCandidate): T | null {
  let best: T | null = null;
  let peak = 0;
  for (const row of rows) {
    const candidate = getCandidate(row);
    const rate = observedValue(candidate.decode_tok_s);
    if (candidate.evaluated && candidate.eligible && rate !== null && rate > peak) {
      best = row;
      peak = rate;
    }
  }
  return best;
}

function observedValue(value: unknown): number | null {
  return typeof value === 'number' && Number.isFinite(value) && value > 0 ? value : null;
}

export function clientTtftValue(
  value: unknown,
  provenance?: { kind: string; unit?: string; timing_source?: string; boundary?: string },
): number | null {
  if ((provenance?.kind === 'historical_measured' || provenance?.kind === 'live_measured')
    && provenance.unit === 'ms' && provenance.timing_source === 'client_stream_first_token'
    && provenance.boundary === 'client_request_to_first_token') {
    return observedValue(value);
  }
  return null;
}

export function computeDualLogLogRoofline(series: LiveBenchmarkPoint[]): DualLogLogRooflineGeometry {
  const { plotLeft, plotRight, plotTop, plotBottom } = DUAL_ROOFLINE_BOUNDS;
  const ridgeX = dualLogX(1);

  // Left: Throughput Roofline (0.01, 0.01) -> (1, 1) -> (10, 1) [NVIDIA log10 1% -> 100%]
  const thrLeftY = dualLogYThroughput(0.01);
  const thrCeilY = dualLogYThroughput(1);
  const thrRoofPath = `M ${plotLeft} ${thrLeftY} L ${ridgeX} ${thrCeilY} L ${plotRight} ${thrCeilY}`;
  const thrFeasibleFill = `M ${plotLeft} ${thrLeftY} L ${ridgeX} ${thrCeilY} L ${plotRight} ${thrCeilY} L ${plotRight} ${plotBottom} L ${plotLeft} ${plotBottom} Z`;

  // Right: TTFT Latency Lower Bound (0.01, 100) -> (1, 1) -> (10, 1)
  const ttftLeftY = dualLogYTtft(100);
  const ttftFloorY = dualLogYTtft(1);
  const ttftFloorPath = `M ${plotLeft} ${ttftLeftY} L ${ridgeX} ${ttftFloorY} L ${plotRight} ${ttftFloorY}`;
  const ttftFeasibleFill = `M ${plotLeft} ${plotTop} L ${plotRight} ${plotTop} L ${plotRight} ${ttftFloorY} L ${ridgeX} ${ttftFloorY} L ${plotLeft} ${ttftLeftY} Z`;

  const measuredEntries = series
    .map((point, seriesIndex) => ({ point, seriesIndex }))
    .filter(({ point }) => point.measured && (observedValue(point.dimensions.decode.raw_value) !== null || clientTtftValue(point.dimensions.ttft.raw_value, point.dimensions.ttft.provenance) !== null));
  const inFlightCount = series.filter((point) => point.status === 'running').length;

  const stratumCounts: Record<RooflineStratum, number> = { iq2_xs: 0, mxfp4: 0, smoke: 0, other: 0 };
  const stratumSeen: Record<RooflineStratum, number> = { iq2_xs: 0, mxfp4: 0, smoke: 0, other: 0 };
  for (const { point } of measuredEntries) {
    stratumCounts[classifyRooflineStratum(point)] += 1;
  }

  const TTFT_FLOOR_MS = ROOFLINE_DERIVATIONS.ttft.ceiling; // 102.0 ms
  const DECODE_CEIL_TOKS = ROOFLINE_DERIVATIONS.decode.ceiling; // 54.8 tok/s

  const rawPoints: DualRooflinePoint[] = measuredEntries.map(({ point, seriesIndex }, idx) => {
    const stratum = classifyRooflineStratum(point);
    const sIdx = stratumSeen[stratum];
    const sTotal = Math.max(1, stratumCounts[stratum]);
    stratumSeen[stratum] += 1;
    const sProg = sTotal <= 1 ? 0.5 : sIdx / (sTotal - 1);

    const taskLow = String(point.task_id ?? '').toLowerCase();
    const isBaseline = taskLow.includes('stock') || taskLow.includes('baseline');

    const decRaw = point.dimensions.decode.measured ? observedValue(point.dimensions.decode.raw_value) : null;
    const decPct = Number(point.dimensions.decode.pct ?? 0);
    const decodeNormThr = Number(
      Math.max(0.01, Math.min(1, decRaw !== null ? decRaw / DECODE_CEIL_TOKS : decPct / 100)).toFixed(4),
    );

    // Modeled arithmetic intensity I/I* on log10 scale [0.01 .. 10]:
    // Strictly satisfies decodeNormThr <= min(decodeNormI, 1) so feasible results always lie BELOW red roof.
    let decodeNormI: number;
    if (stratum === 'smoke') {
      decodeNormI = Math.pow(10, 0.05 + sProg * 0.55); // compute/ref region [1.12 .. 3.98]
    } else if (stratum === 'iq2_xs') {
      // IQ2_XS reads ~half the weight bytes of MXFP4 -> higher FLOPs/Byte on bandwidth ramp
      decodeNormI = Math.max(decodeNormThr * 1.35, Math.pow(10, -0.42 + sProg * 0.28)); // ~[0.38 .. 0.72]
    } else if (stratum === 'mxfp4') {
      decodeNormI = Math.max(decodeNormThr * 1.35, Math.pow(10, -0.68 + sProg * 0.25)); // ~[0.21 .. 0.37]
    } else {
      decodeNormI = Math.max(decodeNormThr * 1.35, Math.pow(10, -0.55 + sProg * 0.26));
    }
    const diagnostic = point.kernel_profile;
    const ratio = diagnostic?.measured_ai_ratio;
    const calibrated = diagnostic?.counters === 'completed' && !isBaseline
      && !!point.report_sha256 && diagnostic.context.parent_sha256 === point.report_sha256
      && typeof ratio === 'number' && Number.isFinite(ratio) && ratio > 0;
    decodeNormI = calibrated ? ratio : Number(Math.max(0.01, Math.min(10, decodeNormI)).toFixed(3));
    const decodeRoofThr = Number(Math.min(1, decodeNormI).toFixed(4));

    const ttftRaw = point.dimensions.ttft.measured
      ? clientTtftValue(point.dimensions.ttft.raw_value, point.dimensions.ttft.provenance) : null;
    const ttftNormLatency = ttftRaw === null ? null : ttftRaw / TTFT_FLOOR_MS;
    const ttftClippedHigh = ttftNormLatency !== null && ttftNormLatency > 100;
    const ttftPlottedLatency = ttftNormLatency === null ? null : Math.min(100, Math.max(1, ttftNormLatency));

    // Prefill/TTFT typically operates at higher arithmetic intensity (near/above Ridge I/I* = 1)
    // Strictly enforce ttftNormLatency >= max(1, 1/ttftNormI) so feasible results always lie ABOVE blue floor.
    let ttftNormI: number;
    if (stratum === 'smoke') {
      ttftNormI = Math.pow(10, 0.12 + sProg * 0.62); // [1.32 .. 5.5]
    } else if (stratum === 'iq2_xs') {
      ttftNormI = Math.pow(10, -0.12 + sProg * 0.56); // [0.76 .. 2.75]
    } else if (stratum === 'mxfp4') {
      ttftNormI = Math.pow(10, -0.32 + sProg * 0.56); // [0.48 .. 1.74]
    } else {
      ttftNormI = Math.pow(10, -0.18 + sProg * 0.58); // [0.66 .. 2.51]
    }
    // Guarantee feasible above lower bound: 1 / ttftNormI <= ttftNormLatency -> ttftNormI >= 1 / ttftNormLatency
    ttftNormI = Number(Math.max(ttftNormLatency === null ? 0.01 : 1 / Math.max(1, ttftNormLatency), Math.max(0.01, Math.min(10, ttftNormI))).toFixed(3));
    const ttftLowerBound = Number(Math.max(1, 1 / ttftNormI).toFixed(3));

    const peakMemGib = typeof point.dimensions.mem.raw_value === 'number' ? point.dimensions.mem.raw_value : null;
    const memFail = Boolean(point.dimensions.mem.guard_failed);
    const qualFail = Boolean(point.dimensions.quality.guard_failed);
    const gateVerdict: 'PASS' | 'FAIL' | 'INCONCLUSIVE' =
      !point.guard_passed || memFail || qualFail
        ? 'FAIL'
        : point.dimensions.quality.measured && point.dimensions.mem.measured && ttftRaw !== null
          ? 'PASS'
          : 'INCONCLUSIVE';

    return {
      point,
      seriesIndex,
      stratum,
      isBaseline,
      isPareto: false,
      isLatest: idx === measuredEntries.length - 1,
      decodeIntensitySource: calibrated ? 'measured' : 'modeled',
      decodeNormI,
      decodeNormThr,
      decodeRoofThr,
      decodeX: dualLogX(decodeNormI),
      decodeY: dualLogYThroughput(decodeNormThr),
      decodeRawTokS: decRaw,
      decodeRawDisplay: point.dimensions.decode.raw_display,
      ttftNormI,
      ttftNormLatency,
      ttftPlottedLatency,
      ttftClippedHigh,
      ttftLowerBound,
      ttftX: ttftPlottedLatency === null ? null : dualLogX(ttftNormI),
      ttftY: ttftPlottedLatency === null ? null : dualLogYTtft(ttftPlottedLatency),
      ttftRawMs: ttftRaw,
      ttftRawDisplay: point.dimensions.ttft.raw_display,
      peakMemGib,
      gateVerdict,
    };
  });

  // Compute Pareto frontier among non-smoke valid full-model candidates (maximize decode tok/s, minimize peak mem)
  const fullCandidates = rawPoints.filter((p) => p.stratum !== 'smoke' && p.gateVerdict !== 'FAIL' && p.decodeRawTokS !== null && p.peakMemGib !== null);
  for (const cand of fullCandidates) {
    const dominated = fullCandidates.some((other) => {
      if (other === cand) return false;
      const fasterOrEq = (other.decodeRawTokS ?? 0) >= (cand.decodeRawTokS ?? 0);
      const smallerOrEqMem =
        other.peakMemGib !== null && cand.peakMemGib !== null
          ? other.peakMemGib <= cand.peakMemGib
          : other.peakMemGib === cand.peakMemGib;
      const strictlyBetter =
        (other.decodeRawTokS ?? 0) > (cand.decodeRawTokS ?? 0) ||
        (other.peakMemGib !== null && cand.peakMemGib !== null && other.peakMemGib < cand.peakMemGib);
      return fasterOrEq && smallerOrEqMem && strictlyBetter;
    });
    if (!dominated) {
      cand.isPareto = true;
    }
  }

  // Matched-stratum Baseline -> Candidate arrows ONLY (PDF Page 4: never connect unrelated configurations)
  const matchedArrows: MatchedComparisonArrow[] = [];
  for (const stratum of ['iq2_xs', 'mxfp4'] as const) {
    const group = rawPoints.filter((p) => p.stratum === stratum);
    if (group.length < 2) continue;
    const latestCand = [...group].reverse().find((point) => !point.isBaseline);
    const base = latestCand && group.find((point) => point.isBaseline &&
      point.point.target_id === latestCand.point.target_id);
    if (base && latestCand && base !== latestCand) {
      matchedArrows.push({
        stratum,
        from: base,
        to: latestCand,
        decodeSpeedupRatio:
          base.decodeRawTokS && latestCand.decodeRawTokS
            ? Number((latestCand.decodeRawTokS / base.decodeRawTokS).toFixed(2))
            : null,
        ttftRatio:
          base.ttftRawMs && latestCand.ttftRawMs
            ? Number((latestCand.ttftRawMs / base.ttftRawMs).toFixed(2))
            : null,
      });
    }
  }

  return {
    points: rawPoints,
    matchedArrows,
    inFlightCount,
    ridgeX,
    thrRoofPath,
    thrFeasibleFill,
    ttftFloorPath,
    ttftFeasibleFill,
  };
}

// =========================================================================
// DATA-DRIVEN HARDWARE & MODEL PROFILE REGISTRY (Issue #250)
// Eliminates hardcoded Spark GB10 / MiMo or x86-64 CPU+RAM misdetection.
// =========================================================================

export type HardwareProfileId = 'bluezone-sm89' | 'spark-gb10';

export const ANY_MODEL_SCOPE = '*';

export interface QuantCeilingSpec {
  ceilingTokS: number;
  ceilingRangeLabel: string;
  estActiveWeightGB: number;
  color: string;
  soft: string;
  border: string;
}

export interface HardwareModelProfileSpec {
  id: HardwareProfileId;
  shortName: string;
  hardwareLabel: string;
  model: string;
  modelLabel: string;
  peakBandwidthGBs: number;
  effectiveBandwidthGBs: number;
  bandwidthUnitNote: string;
  memoryKind: 'discrete_vram' | 'unified_ram';
  memoryCapValue: number;
  memoryCapUnit: 'MiB' | 'GiB';
  memoryGuardLabel: string;
  ttftFloorMs: number;
  defaultDecodeCeilingTokS: number;
  quantCeilings: Record<string, QuantCeilingSpec>;
  derivations: Record<'decode' | 'ttft', RooflineDerivationSpec>;
}

export const HARDWARE_MODEL_PROFILES: Record<HardwareProfileId, HardwareModelProfileSpec> = {
  'bluezone-sm89': {
    id: 'bluezone-sm89',
    shortName: 'BLUEZONE sm_89',
    hardwareLabel: '2× NVIDIA GeForce RTX 4080 SUPER (sm_89 · 736 GB/s GDDR6X · 16,376 MiB VRAM/card)',
    model: 'Granite-4.0-H-Tiny',
    modelLabel: 'Granite-4.0-H-Tiny (7B-A1B Hybrid Mamba2/MoE)',
    peakBandwidthGBs: 736.0,
    effectiveBandwidthGBs: 662.4,
    bandwidthUnitNote: '736 GB/s GDDR6X peak per card',
    memoryKind: 'discrete_vram',
    memoryCapValue: 16376,
    memoryCapUnit: 'MiB',
    memoryGuardLabel: 'Discrete VRAM ≤ 16,376 MiB / card (sm_89)',
    ttftFloorMs: 32.0,
    defaultDecodeCeilingTokS: 1056.0,
    quantCeilings: {
      Q4_K_M: {
        ceilingTokS: 1056.0,
        ceilingRangeLabel: '981–1,132 tok/s',
        estActiveWeightGB: 0.70,
        color: '#2563eb',
        soft: '#eff6ff',
        border: '#bfdbfe',
      },
      Q2_K: {
        ceilingTokS: 1738.0,
        ceilingRangeLabel: '1,636–1,840 tok/s',
        estActiveWeightGB: 0.42,
        color: '#059669',
        soft: '#ecfdf5',
        border: '#a7f3d0',
      },
      Q8_0: {
        ceilingTokS: 620.0,
        ceilingRangeLabel: '580–660 tok/s',
        estActiveWeightGB: 1.18,
        color: '#7c3aed',
        soft: '#f5f3ff',
        border: '#ddd6fe',
      },
    },
    derivations: {
      decode: {
        label: '1. Useful Decode Throughput (bluezone-sm89)',
        shortTitle: 'Granite-4.0-H-Tiny Decode Ceiling — Q4_K_M: 981–1,132 tok/s · Q2_K: 1,636–1,840 tok/s',
        unit: 'tok/s',
        ceiling: 1056.0,
        higherBetter: true,
        color: '#b91c1c',
        soft: '#fef2f2',
        border: '#fecaca',
        bound: 'GDDR6X Discrete VRAM Bandwidth Bound (736 GB/s per RTX 4080 SUPER · sm_89)',
        whyLimit:
          'Single-request decode for Granite-4.0-H-Tiny (7B total, ~1B active hybrid Mamba2/MoE) streams active quantized weights plus recurrent/KV state from 736 GB/s GDDR6X VRAM. Per-quantization weight size sets separate ceilings for Q4_K_M vs Q2_K; total DRAM traffic requires hardware counters.',
        inputs: [
          ['Target GPU Profile', 'bluezone-sm89 (2× RTX 4080 SUPER, Ada Lovelace sm_89)'],
          ['Discrete VRAM / Card', '16,376 MiB GDDR6X (NOT host x86 184 GiB DDR5 RAM)'],
          ['Peak Memory Bandwidth', '736.0 GB/s GDDR6X per card (662.4 GB/s @ 90% eff.)'],
          ['Model Workload', 'Granite-4.0-H-Tiny (7B-A1B Hybrid SSM/MoE)'],
          ['Q4_K_M Decode Ceiling', '981–1,132 tok/s (~0.65–0.75 GB/tok)'],
          ['Q2_K Decode Ceiling', '1,636–1,840 tok/s (~0.40–0.45 GB/tok; Big-Jump: 461.9–492.8 tok/s)'],
        ],
        formulaBlock: `1) Implied Bandwidth Formula (engineering_report.py):
   Implied_BW (GB/s) = Fresh_Decode (tok/s) × Est_Active_Weight (GB/tok)

2) Precision-Specific Decode Ceilings @ 736 GB/s GDDR6X:
   Q4_K_M (~0.65–0.75 GB/tok): 736 ÷ [0.75..0.65] = 981–1,132 tok/s
   Q2_K   (~0.40–0.45 GB/tok): 736 ÷ [0.45..0.40] = 1,636–1,840 tok/s

3) X-Factor Speedup vs Matched GPU Stock:
   X = Observed_Fresh_Decode ÷ Matched_Stock_Decode`,
        qaTitle: 'Manager Q&A · "Why separate Q4_K_M and Q2_K ceilings instead of one shared line?"',
        qaAnswer:
          'Per Roofline Design §2 & §4, Q2_K and Q4_K_M move different bytes per token and use distinct dequantization kernels. Keeping precision-specific ceilings prevents confusing bandwidth reduction with kernel efficiency.',
      },
      ttft: {
        label: '2. Client TTFT Latency Floor (bluezone-sm89)',
        shortTitle: 'Granite-4.0-H-Tiny Prefill / TTFT Lower Bound (32.0 ms Ada Tensor Core Floor)',
        unit: 'ms',
        ceiling: 32.0,
        higherBetter: false,
        color: '#1d4ed8',
        soft: '#eff6ff',
        border: '#bfdbfe',
        bound: 'Ada Lovelace sm_89 Compute-Time Floor + Launch Overhead (lower is better)',
        whyLimit:
          'Prefilling the prompt across hybrid Mamba2/MoE layers is compute-bound on RTX 4080 SUPER Tensor Cores plus fixed CUDA kernel/HTTP stream dispatch (~32 ms floor; observed Granite waves land around 43–50 ms = ~1.4× floor).',
        inputs: [
          ['Target GPU Profile', 'bluezone-sm89 (RTX 4080 SUPER · 52 TFLOPS FP32 / >200 TFLOPS FP16)'],
          ['Model Workload', 'Granite-4.0-H-Tiny (7B-A1B Hybrid SSM/MoE)'],
          ['Compute-Time Floor', '32.0 ms theoretical lower bound (1.0× on right Log-Log chart)'],
          ['Observed Stock Range', '~44.6 ms (Q4_K_M) / ~49.6 ms (Q2_K) = 1.39×–1.55× floor'],
          ['Promotion Latency Gate', 'TTFT regression ≤ 5% vs matched stock baseline'],
        ],
        formulaBlock: `1) TTFT Lower Bound Equation (Roofline Design §2):
   T_TTFT >= max(F / P_ref, D / B_ref)

2) Normalized TTFT Ratio (Right Log-Log Y-Axis, lower is better):
   Norm_TTFT = Observed_TTFT_ms ÷ 32.0 ms  (feasible points lie ABOVE 1.0×)`,
        qaTitle: 'Manager Q&A · "Why does the TTFT chart curve slope downward then flatten?"',
        qaAnswer:
          'Latency is the inverse of speed: as arithmetic intensity increases, memory-transfer time falls inversely until compute time hits the flat 1× compute-time floor.',
      },
    },
  },
  'spark-gb10': {
    id: 'spark-gb10',
    shortName: 'SPARK GB10',
    hardwareLabel: 'NVIDIA DGX Spark GB10 (arm64 · Blackwell · 273 GB/s LPDDR5x · 128 GB Unified RAM)',
    model: 'MiMo',
    modelLabel: 'MiMo (>200B MoE · MXFP4 / IQ2_XS)',
    peakBandwidthGBs: 273.0,
    effectiveBandwidthGBs: 234.78,
    bandwidthUnitNote: '273 GB/s LPDDR5x unified RAM (234.8 GB/s @ 86% η_bus)',
    memoryKind: 'unified_ram',
    memoryCapValue: 108.0,
    memoryCapUnit: 'GiB',
    memoryGuardLabel: 'cgroup v2 Unified RAM ≤ 108.0 GiB (memory_pool: null)',
    ttftFloorMs: 102.0,
    defaultDecodeCeilingTokS: 54.8,
    quantCeilings: {
      MXFP4: {
        ceilingTokS: 54.8,
        ceilingRangeLabel: '54.8 tok/s',
        estActiveWeightGB: 4.28,
        color: '#2563eb',
        soft: '#eff6ff',
        border: '#bfdbfe',
      },
      IQ2_XS: {
        ceilingTokS: 92.0,
        ceilingRangeLabel: '~92 tok/s',
        estActiveWeightGB: 2.55,
        color: '#059669',
        soft: '#ecfdf5',
        border: '#a7f3d0',
      },
    },
    derivations: {
      decode: ROOFLINE_DERIVATIONS.decode,
      ttft: ROOFLINE_DERIVATIONS.ttft,
    },
  },
};

const QUANT_SCALE_PALETTE: Record<string, { factor: number; color: string; soft: string; border: string }> = {
  IQ2_XS: { factor: 0.50, color: '#059669', soft: '#ecfdf5', border: '#a7f3d0' },
  Q2_K: { factor: 0.60, color: '#059669', soft: '#ecfdf5', border: '#a7f3d0' },
  Q3_K_M: { factor: 0.78, color: '#0d9488', soft: '#f0fdfa', border: '#99f6e4' },
  Q4_K_M: { factor: 1.0, color: '#2563eb', soft: '#eff6ff', border: '#bfdbfe' },
  Q4_0: { factor: 0.96, color: '#2563eb', soft: '#eff6ff', border: '#bfdbfe' },
  MXFP4: { factor: 1.0, color: '#2563eb', soft: '#eff6ff', border: '#bfdbfe' },
  Q5_K_M: { factor: 1.18, color: '#4f46e5', soft: '#eef2ff', border: '#c7d2fe' },
  Q6_K: { factor: 1.38, color: '#7c3aed', soft: '#f5f3ff', border: '#ddd6fe' },
  Q8_0: { factor: 1.72, color: '#7c3aed', soft: '#f5f3ff', border: '#ddd6fe' },
  F16: { factor: 3.25, color: '#c026d3', soft: '#fdf4ff', border: '#f5d0fe' },
};

export function isAnyModelScope(model: string | null | undefined): boolean {
  const normalized = (model ?? '').trim().toLowerCase();
  return normalized === '' || normalized === ANY_MODEL_SCOPE || normalized === 'all' || normalized === 'any';
}

export function normalizeBenchmarkModelName(raw: string | null | undefined): string {
  const normalized = (raw ?? '').trim().toLowerCase();
  if (!normalized || normalized === 'unknown') return '';
  return normalized.replace(/^model\//, '');
}

export function isHardwareProfileId(value: string | null | undefined): value is HardwareProfileId {
  return value === 'bluezone-sm89' || value === 'spark-gb10';
}

function quantScaleFor(quantKey: string): { factor: number; color: string; soft: string; border: string } {
  const upper = quantKey.trim().toUpperCase();
  if (QUANT_SCALE_PALETTE[upper]) return QUANT_SCALE_PALETTE[upper];
  if (upper.includes('IQ2') || upper.includes('Q2')) return QUANT_SCALE_PALETTE.Q2_K;
  if (upper.includes('Q3')) return QUANT_SCALE_PALETTE.Q3_K_M;
  if (upper.includes('Q5')) return QUANT_SCALE_PALETTE.Q5_K_M;
  if (upper.includes('Q6')) return QUANT_SCALE_PALETTE.Q6_K;
  if (upper.includes('Q8')) return QUANT_SCALE_PALETTE.Q8_0;
  if (upper.includes('F16') || upper.includes('BF16')) return QUANT_SCALE_PALETTE.F16;
  return QUANT_SCALE_PALETTE.Q4_K_M;
}

function buildQuantCeiling(peakBandwidthGBs: number, baseQ4WeightGB: number, quantKey: string): QuantCeilingSpec {
  const scale = quantScaleFor(quantKey);
  const estActiveWeightGB = Number(Math.max(0.2, baseQ4WeightGB * scale.factor).toFixed(2));
  const ceilingTokS = Number((peakBandwidthGBs / estActiveWeightGB).toFixed(1));
  return {
    ceilingTokS,
    ceilingRangeLabel: `~${Math.round(ceilingTokS).toLocaleString()} tok/s`,
    estActiveWeightGB,
    color: scale.color,
    soft: scale.soft,
    border: scale.border,
  };
}

export function resolveQuantCeiling(profile: HardwareModelProfileSpec, quantKey: string): QuantCeilingSpec {
  const upper = (quantKey || 'Q4_K_M').trim().toUpperCase();
  const exact = profile.quantCeilings[upper];
  if (exact) return exact;
  const fallbackQ4GB =
    profile.quantCeilings.Q4_K_M?.estActiveWeightGB ??
    profile.peakBandwidthGBs / Math.max(1, profile.defaultDecodeCeilingTokS);
  return buildQuantCeiling(profile.peakBandwidthGBs, fallbackQ4GB, upper);
}

function findCatalogModelEntry(
  catalog: CockpitModelCatalogPayload | null | undefined,
  modelName: string,
): CockpitModelEntry | null {
  const target = normalizeBenchmarkModelName(modelName);
  if (!target || !catalog?.models?.length) return null;
  return (
    catalog.models.find(
      (entry) =>
        normalizeBenchmarkModelName(entry.model_id) === target ||
        normalizeBenchmarkModelName(entry.label) === target,
    ) ?? null
  );
}

function estimateActiveWeightQ4GB(
  modelName: string,
  catalogModel: CockpitModelEntry | null,
  fallbackQ4GB: number,
): number {
  const activeMatch = modelName.match(/-A(\d+(?:\.\d+)?)B\b/i);
  if (activeMatch) {
    const activeBillions = Number(activeMatch[1]);
    if (Number.isFinite(activeBillions) && activeBillions > 0) {
      return Number(Math.max(0.35, activeBillions * 0.65).toFixed(2));
    }
  }
  const vramGb = catalogModel?.vram_gb;
  if (typeof vramGb === 'number' && Number.isFinite(vramGb) && vramGb > 0) {
    const isMoe = Boolean(
      catalogModel?.packs?.some((pack) => Boolean(pack.gguf_inspection?.is_moe)) ||
      catalogModel?.architecture?.toLowerCase().includes('moe'),
    );
    const activeRatio = isMoe ? 0.22 : 0.85;
    return Number(Math.max(0.45, vramGb * activeRatio).toFixed(2));
  }
  const paramMatch = modelName.match(/(?:^|[-_ /])(\d+(?:\.\d+)?)B(?:\b|[-_])/i);
  if (paramMatch) {
    const totalBillions = Number(paramMatch[1]);
    if (Number.isFinite(totalBillions) && totalBillions > 0) {
      return Number(Math.max(0.45, totalBillions * 0.65).toFixed(2));
    }
  }
  return fallbackQ4GB;
}

export interface ResolveHardwareModelProfileOptions {
  model?: string | null;
  catalog?: CockpitModelCatalogPayload | null;
  catalogModel?: CockpitModelEntry | null;
  targetCatalog?: CockpitTargetCatalogEntry | null;
}

export function resolveHardwareModelProfile(
  profileId: HardwareProfileId,
  options?: ResolveHardwareModelProfileOptions,
): HardwareModelProfileSpec {
  const base = HARDWARE_MODEL_PROFILES[profileId];
  const targetCatalog =
    options?.targetCatalog ??
    options?.catalog?.targets?.find((t) => t.target_profile.toLowerCase() === profileId) ??
    null;
  const peakBandwidthGBs =
    typeof targetCatalog?.peak_bandwidth_gbs === 'number' && targetCatalog.peak_bandwidth_gbs > 0
      ? targetCatalog.peak_bandwidth_gbs
      : base.peakBandwidthGBs;
  const effectiveBandwidthGBs = Number((peakBandwidthGBs * (base.effectiveBandwidthGBs / base.peakBandwidthGBs)).toFixed(2));
  const requestedModel = options?.model?.trim();

  if (!requestedModel || normalizeBenchmarkModelName(requestedModel) === normalizeBenchmarkModelName(base.model)) {
    if (peakBandwidthGBs === base.peakBandwidthGBs) return base;
    return {
      ...base,
      peakBandwidthGBs,
      effectiveBandwidthGBs,
    };
  }

  if (isAnyModelScope(requestedModel)) {
    return {
      ...base,
      model: ANY_MODEL_SCOPE,
      modelLabel: 'All Models',
      peakBandwidthGBs,
      effectiveBandwidthGBs,
      derivations: {
        decode: {
          ...base.derivations.decode,
          shortTitle: `${base.shortName} Decode Ceiling — All Scoped Models (${peakBandwidthGBs} GB/s reference)`,
          whyLimit: `Single-request decode streams active quantized weights plus KV/state from ${peakBandwidthGBs} GB/s memory bandwidth on ${base.shortName}. Select a single model to inspect model-specific weight ceilings.`,
          inputs: [
            ['Target GPU Profile', base.hardwareLabel],
            ['Active Scope', 'All known models on this hardware profile'],
            ['Peak Memory Bandwidth', `${peakBandwidthGBs} GB/s (${effectiveBandwidthGBs} GB/s eff.)`],
            ['Memory Guard', base.memoryGuardLabel],
          ],
        },
        ttft: {
          ...base.derivations.ttft,
          shortTitle: `${base.shortName} Prefill / TTFT Lower Bound (${base.ttftFloorMs} ms reference floor)`,
          inputs: [
            ['Target GPU Profile', base.hardwareLabel],
            ['Active Scope', 'All known models on this hardware profile'],
            ['Compute-Time Floor', `${base.ttftFloorMs} ms modeled lower bound`],
          ],
        },
      },
    };
  }

  const catalogModel = options?.catalogModel ?? findCatalogModelEntry(options?.catalog, requestedModel);
  const fallbackQ4GB =
    base.quantCeilings.Q4_K_M?.estActiveWeightGB ??
    peakBandwidthGBs / Math.max(1, base.defaultDecodeCeilingTokS);
  const baseQ4WeightGB = estimateActiveWeightQ4GB(requestedModel, catalogModel, fallbackQ4GB);
  const quantKeys = new Set<string>(['Q4_K_M', 'Q2_K', 'Q8_0']);
  for (const pack of catalogModel?.packs ?? []) {
    const q = pack.quant?.trim().toUpperCase();
    if (q) quantKeys.add(q);
  }
  const quantCeilings: Record<string, QuantCeilingSpec> = {};
  for (const q of quantKeys) {
    quantCeilings[q] = buildQuantCeiling(peakBandwidthGBs, baseQ4WeightGB, q);
  }
  const defaultDecodeCeilingTokS = quantCeilings.Q4_K_M?.ceilingTokS ?? base.defaultDecodeCeilingTokS;
  const archNote = catalogModel?.architecture ? ` (${catalogModel.architecture})` : '';
  const modelLabel = `${requestedModel}${archNote}`;

  return {
    ...base,
    model: requestedModel,
    modelLabel,
    peakBandwidthGBs,
    effectiveBandwidthGBs,
    defaultDecodeCeilingTokS,
    quantCeilings,
    derivations: {
      decode: {
        ...base.derivations.decode,
        shortTitle: `${requestedModel} Decode Ceiling — Q4_K_M: ${quantCeilings.Q4_K_M.ceilingRangeLabel} · Q2_K: ${quantCeilings.Q2_K.ceilingRangeLabel}`,
        ceiling: defaultDecodeCeilingTokS,
        whyLimit: `Single-request decode for ${modelLabel} streams active quantized weights plus KV/state from ${peakBandwidthGBs} GB/s memory bandwidth on ${base.shortName}. Modeled ceilings scale with quantization weight size; total DRAM traffic requires hardware counters.`,
        inputs: [
          ['Target GPU Profile', base.hardwareLabel],
          ['Model Workload', modelLabel],
          ['Peak Memory Bandwidth', `${peakBandwidthGBs} GB/s (${effectiveBandwidthGBs} GB/s eff.)`],
          ['Memory Guard', base.memoryGuardLabel],
          ['Q4_K_M Modeled Ceiling', `${quantCeilings.Q4_K_M.ceilingRangeLabel} (~${quantCeilings.Q4_K_M.estActiveWeightGB} GB/tok)`],
          ['Q2_K Modeled Ceiling', `${quantCeilings.Q2_K.ceilingRangeLabel} (~${quantCeilings.Q2_K.estActiveWeightGB} GB/tok)`],
        ],
        formulaBlock: `1) Implied Bandwidth Formula:
   Implied_BW (GB/s) = Fresh_Decode (tok/s) × Est_Active_Weight (GB/tok)

2) Modeled Precision Ceilings @ ${peakBandwidthGBs} GB/s:
   Q4_K_M (~${quantCeilings.Q4_K_M.estActiveWeightGB} GB/tok): ${peakBandwidthGBs} ÷ ${quantCeilings.Q4_K_M.estActiveWeightGB} = ${quantCeilings.Q4_K_M.ceilingTokS} tok/s
   Q2_K   (~${quantCeilings.Q2_K.estActiveWeightGB} GB/tok): ${peakBandwidthGBs} ÷ ${quantCeilings.Q2_K.estActiveWeightGB} = ${quantCeilings.Q2_K.ceilingTokS} tok/s

3) X-Factor Speedup vs Matched GPU Stock:
   X = Observed_Fresh_Decode ÷ Matched_Stock_Decode`,
      },
      ttft: {
        ...base.derivations.ttft,
        shortTitle: `${requestedModel} Prefill / TTFT Lower Bound (${base.ttftFloorMs} ms hardware floor)`,
        inputs: [
          ['Target GPU Profile', base.hardwareLabel],
          ['Model Workload', modelLabel],
          ['Compute-Time Floor', `${base.ttftFloorMs} ms modeled lower bound`],
          ['Promotion Latency Gate', 'TTFT regression ≤ 5% vs matched stock baseline'],
        ],
      },
    },
  };
}

export function matchesBenchmarkScope(
  observation: { target_profile?: string | null; model?: string | null },
  profile: HardwareModelProfileSpec,
  selectedModel?: string | null,
): boolean {
  const obsTarget = observation.target_profile?.trim().toLowerCase() ?? '';
  if (!obsTarget || obsTarget === 'unknown' || obsTarget !== profile.id.toLowerCase()) {
    return false;
  }
  const obsModel = normalizeBenchmarkModelName(observation.model);
  if (!obsModel) {
    return false;
  }
  const targetScope = selectedModel !== undefined ? selectedModel : profile.model;
  if (isAnyModelScope(targetScope)) {
    return true;
  }
  return obsModel === normalizeBenchmarkModelName(targetScope);
}

export function scopedLabSeries(snapshot: CockpitSnapshot | null, profile: HardwareModelProfileSpec): LiveBenchmarkPoint[] {
  return (snapshot?.live_benchmark.series ?? []).filter((point) => matchesBenchmarkScope(point, profile));
}

export function scopedWaveCandidates(wave: CdrWaveSummary, profile: HardwareModelProfileSpec): CdrWaveCandidate[] {
  return wave.candidates.filter((candidate) => matchesBenchmarkScope({
    target_profile: candidate.target_profile ?? wave.target_profile,
    model: candidate.model ?? wave.model,
  }, profile));
}

export function availableModelsForHardwareProfile(
  snapshot: CockpitSnapshot | null,
  profileId: HardwareProfileId,
  catalog?: CockpitModelCatalogPayload | null,
): string[] {
  const seen = new Set<string>();
  const models: string[] = [];
  const addModel = (raw: string | null | undefined) => {
    const trimmed = (raw ?? '').trim();
    const key = normalizeBenchmarkModelName(trimmed);
    if (!key || seen.has(key)) return;
    seen.add(key);
    models.push(trimmed);
  };

  const activeHint = snapshot?.cdr_waves?.active_profile;
  if (activeHint?.target_profile?.toLowerCase() === profileId) {
    addModel(activeHint.model);
  }
  for (const wave of snapshot?.cdr_waves?.waves ?? []) {
    if (wave.target_profile?.toLowerCase() === profileId) {
      addModel(wave.model);
      for (const cand of wave.candidates) {
        if ((cand.target_profile ?? wave.target_profile)?.toLowerCase() === profileId) {
          addModel(cand.model);
        }
      }
    }
  }
  for (const point of snapshot?.live_benchmark.series ?? []) {
    if (point.target_profile?.toLowerCase() === profileId) {
      addModel(point.model);
    }
  }
  for (const entry of catalog?.models ?? []) {
    const compatible =
      entry.compatible_targets.length === 0 ||
      entry.compatible_targets.some((t) => t.toLowerCase() === profileId);
    if (!compatible) continue;
    const idNorm = normalizeBenchmarkModelName(entry.model_id);
    const labelNorm = normalizeBenchmarkModelName(entry.label);
    if ((idNorm && seen.has(idNorm)) || (labelNorm && seen.has(labelNorm))) continue;
    const preferredName = labelNorm === idNorm ? entry.label : entry.model_id.replace(/^model\//i, '');
    addModel(preferredName);
  }

  return models;
}

export function defaultModelForHardwareProfile(
  snapshot: CockpitSnapshot | null,
  profileId: HardwareProfileId,
): string {
  const activeHint = snapshot?.cdr_waves?.active_profile;
  if (activeHint?.target_profile?.toLowerCase() === profileId && normalizeBenchmarkModelName(activeHint.model)) {
    return activeHint.model.trim();
  }
  const waves = snapshot?.cdr_waves?.waves ?? [];
  for (let i = waves.length - 1; i >= 0; i -= 1) {
    const wave = waves[i];
    if (wave.target_profile?.toLowerCase() === profileId && normalizeBenchmarkModelName(wave.model)) {
      return wave.model.trim();
    }
  }
  const series = snapshot?.live_benchmark.series ?? [];
  for (let i = series.length - 1; i >= 0; i -= 1) {
    const point = series[i];
    if (point.measured && point.target_profile?.toLowerCase() === profileId && normalizeBenchmarkModelName(point.model)) {
      return point.model!.trim();
    }
  }
  return HARDWARE_MODEL_PROFILES[profileId].model;
}

export interface ResolveHardwareProfileOptions {
  modelOverride?: string | null;
  catalog?: CockpitModelCatalogPayload | null;
}

export interface ResolvedHardwareContext {
  profile: HardwareModelProfileSpec;
  detectedFrom: string;
  hasBluezoneWaves: boolean;
  hasSparkSeries: boolean;
  availableModels: string[];
  selectedModel: string;
}

/**
 * Resolves the active target_profile & model from live snapshot data (cdr_waves, Lab targets,
 * benchmark series) without falling back to host x86-64 CPU + 184 GiB DDR5 RAM.
 */
export function activeContinuousCampaign(snapshot: CockpitSnapshot | null) {
  const runs = snapshot?.continuous_runs;
  return runs?.campaigns.find((campaign) =>
    campaign.campaign_id === runs.active_campaign_id &&
    (campaign.status === 'running' || campaign.status === 'stopping_after_current'),
  );
}

export function resolveActiveHardwareProfile(
  snapshot: CockpitSnapshot | null,
  manualOverride?: HardwareProfileId | null,
  options?: ResolveHardwareProfileOptions,
): ResolvedHardwareContext {
  const waves = snapshot?.cdr_waves?.waves ?? [];
  const bluezoneAny = resolveHardwareModelProfile('bluezone-sm89', { model: ANY_MODEL_SCOPE });
  const sparkAny = resolveHardwareModelProfile('spark-gb10', { model: ANY_MODEL_SCOPE });
  const bluezoneWaves = waves.filter((wave) => matchesBenchmarkScope(wave, bluezoneAny));
  const sparkWaves = waves.filter((wave) => matchesBenchmarkScope(wave, sparkAny));
  const sparkSeries = scopedLabSeries(snapshot, sparkAny).filter((point) => point.measured);
  const hasBluezoneWaves = bluezoneWaves.length > 0;
  const hasSparkSeries = sparkSeries.length > 0 || sparkWaves.length > 0;

  let profileId: HardwareProfileId;
  let detectedFrom: string;

  if (manualOverride && HARDWARE_MODEL_PROFILES[manualOverride]) {
    profileId = manualOverride;
    detectedFrom = 'user_selector';
  } else {
    const activeHint = snapshot?.cdr_waves?.active_profile;
    if (
      activeHint &&
      isHardwareProfileId(activeHint.target_profile) &&
      normalizeBenchmarkModelName(activeHint.model)
    ) {
      profileId = activeHint.target_profile;
      detectedFrom = activeHint.source || 'cdr_waves.active_profile';
    } else {
      const labTargets = snapshot?.loops.lab.targets ?? [];
      const enabledSm89 = labTargets.find((t) => t.enabled && t.profile === 'bluezone-sm89');
      if (enabledSm89 || hasBluezoneWaves) {
        profileId = 'bluezone-sm89';
        detectedFrom = enabledSm89 ? `lab.target:${enabledSm89.target_id}` : 'cdr_waves';
      } else if (hasSparkSeries) {
        profileId = 'spark-gb10';
        detectedFrom = 'lab.spark_series';
      } else {
        profileId = 'bluezone-sm89';
        detectedFrom = 'default_gpu_profile';
      }
    }
  }

  const requestedModel = options?.modelOverride;
  const chosenModel =
    requestedModel !== undefined && requestedModel !== null
      ? isAnyModelScope(requestedModel)
        ? ANY_MODEL_SCOPE
        : requestedModel.trim()
      : defaultModelForHardwareProfile(snapshot, profileId);

  const profile = resolveHardwareModelProfile(profileId, {
    model: chosenModel,
    catalog: options?.catalog,
  });
  const availableModels = availableModelsForHardwareProfile(snapshot, profileId, options?.catalog);

  return {
    profile,
    detectedFrom,
    hasBluezoneWaves,
    hasSparkSeries,
    availableModels,
    selectedModel: profile.model,
  };
}

export interface WaveRooflinePoint {
  waveId: string;
  waveLabel: string;
  candidate: CdrWaveCandidate;
  quantKey: string;
  color: string;
  ceilingTokS: number;
  impliedBandwidthGBs: number | null;
  decodeIntensitySource: 'measured' | 'modeled';
  decodeNormI: number;
  decodeNormThr: number;
  decodeRoofThr: number;
  decodeX: number;
  decodeY: number;
  ttftNormI: number;
  ttftNormLatency: number | null;
  ttftPlottedLatency: number | null;
  ttftLowerBound: number;
  ttftX: number | null;
  ttftY: number | null;
  isLatestWinner: boolean;
  isPareto: boolean;
}

export interface WaveDualLogLogGeometry {
  points: WaveRooflinePoint[];
  matchedArrows: Array<{ quantKey: string; from: WaveRooflinePoint; to: WaveRooflinePoint; speedupX: number | null }>;
  ridgeX: number;
  thrRoofPath: string;
  thrFeasibleFill: string;
  ttftFloorPath: string;
  ttftFeasibleFill: string;
}

/**
 * Projects real C x D x R wave candidates (e.g. bluezone-sm89 + Granite-4.0-H-Tiny Q4_K_M & Q2_K)
 * onto the exact Figure 1 side-by-side Log-Log Roofline using precision-specific ceilings.
 */
export function computeWaveDualLogLogRoofline(
  waves: CdrWaveSummary[],
  profile: HardwareModelProfileSpec,
): WaveDualLogLogGeometry {
  const { plotLeft, plotRight, plotTop, plotBottom } = DUAL_ROOFLINE_BOUNDS;
  const ridgeX = dualLogX(1);
  const thrLeftY = dualLogYThroughput(0.01);
  const thrCeilY = dualLogYThroughput(1);
  const thrRoofPath = `M ${plotLeft} ${thrLeftY} L ${ridgeX} ${thrCeilY} L ${plotRight} ${thrCeilY}`;
  const thrFeasibleFill = `M ${plotLeft} ${thrLeftY} L ${ridgeX} ${thrCeilY} L ${plotRight} ${thrCeilY} L ${plotRight} ${plotBottom} L ${plotLeft} ${plotBottom} Z`;
  const ttftLeftY = dualLogYTtft(100);
  const ttftFloorY = dualLogYTtft(1);
  const ttftFloorPath = `M ${plotLeft} ${ttftLeftY} L ${ridgeX} ${ttftFloorY} L ${plotRight} ${ttftFloorY}`;
  const ttftFeasibleFill = `M ${plotLeft} ${plotTop} L ${plotRight} ${plotTop} L ${plotRight} ${ttftFloorY} L ${ridgeX} ${ttftFloorY} L ${plotLeft} ${ttftLeftY} Z`;

  const flatRows: Array<{ wave: CdrWaveSummary; cand: CdrWaveCandidate }> = [];
  for (const w of waves) {
    for (const c of scopedWaveCandidates(w, profile)) {
      if (c.evaluated && observedValue(c.decode_tok_s) !== null) {
        flatRows.push({ wave: w, cand: c });
      }
    }
  }

  const quantTotals: Record<string, number> = {};
  const quantSeen: Record<string, number> = {};
  for (const { cand } of flatRows) {
    const q = (cand.quant || 'Q4_K_M').toUpperCase();
    quantTotals[q] = (quantTotals[q] ?? 0) + 1;
  }

  let bestEligibleDecode = 0;
  for (const { cand } of flatRows) {
    if (cand.eligible && (cand.decode_tok_s ?? 0) > bestEligibleDecode) {
      bestEligibleDecode = cand.decode_tok_s ?? 0;
    }
  }

  const points: WaveRooflinePoint[] = flatRows.map(({ wave, cand }) => {
    const q = (cand.quant || 'Q4_K_M').toUpperCase();
    const qSpec = resolveQuantCeiling(profile, q);
    const qIdx = quantSeen[q] ?? 0;
    const qTot = Math.max(1, quantTotals[q] ?? 1);
    quantSeen[q] = qIdx + 1;
    const prog = qTot <= 1 ? 0.5 : qIdx / (qTot - 1);

    const decodeTokS = cand.decode_tok_s!;
    const ceilingTokS = qSpec.ceilingTokS;
    const decodeNormThr = Number(Math.max(0.01, Math.min(1, decodeTokS / ceilingTokS)).toFixed(4));
    const impliedBandwidthGBs = Number((decodeTokS * qSpec.estActiveWeightGB).toFixed(1));

    // Modeled arithmetic intensity on NVIDIA log10 bandwidth ramp (Q2_K reads fewer bytes -> higher I/I* than Q4_K_M)
    const baseLogI = q.includes('Q2') || q.includes('IQ2') ? -0.40 : -0.62;
    const diagnostic = cand.kernel_profile;
    const ratio = diagnostic?.measured_ai_ratio;
    const calibrated = diagnostic?.counters === 'completed'
      && diagnostic.context.candidate_id === cand.id
      && diagnostic.context.target_profile === wave.target_profile
      && wave.target_profile === profile.id && cand.eligible && !cand.control
      && typeof ratio === 'number' && Number.isFinite(ratio) && ratio > 0;
    const estimate = Math.max(decodeNormThr * 1.25, Math.pow(10, baseLogI + prog * 0.25));
    const decodeNormI = calibrated ? ratio : Number(Math.max(0.01, Math.min(10, estimate)).toFixed(3));
    const decodeRoofThr = Number(Math.min(1, decodeNormI).toFixed(4));

    const ttftRaw = clientTtftValue(cand.ttft_ms, cand.ttft_provenance);
    const ttftNormLatency = ttftRaw === null ? null : ttftRaw / profile.ttftFloorMs;
    const ttftPlottedLatency = ttftNormLatency === null ? null : Math.min(100, Math.max(1, ttftNormLatency));
    const baseTtftLogI = q.includes('Q2') || q.includes('IQ2') ? 0.05 : -0.14;
    let ttftNormI = Math.pow(10, baseTtftLogI + prog * 0.50);
    ttftNormI = Number(Math.max(ttftNormLatency === null ? 0.01 : 1 / Math.max(1, ttftNormLatency), Math.max(0.01, Math.min(10, ttftNormI))).toFixed(3));
    const ttftLowerBound = Number(Math.max(1, 1 / ttftNormI).toFixed(3));

    return {
      waveId: wave.wave_id,
      waveLabel: wave.label,
      candidate: cand,
      quantKey: q,
      color: qSpec.color,
      ceilingTokS,
      impliedBandwidthGBs,
      decodeIntensitySource: calibrated ? 'measured' : 'modeled',
      decodeNormI,
      decodeNormThr,
      decodeRoofThr,
      decodeX: dualLogX(decodeNormI),
      decodeY: dualLogYThroughput(decodeNormThr),
      ttftNormI,
      ttftNormLatency,
      ttftPlottedLatency,
      ttftLowerBound,
      ttftX: ttftPlottedLatency === null ? null : dualLogX(ttftNormI),
      ttftY: ttftPlottedLatency === null ? null : dualLogYTtft(ttftPlottedLatency),
      isLatestWinner: cand.eligible && decodeTokS === bestEligibleDecode,
      isPareto: false,
    };
  });

  // Matched-quant Stock Control -> Best Eligible Candidate arrow per precision stratum
  const matchedArrows: Array<{ quantKey: string; from: WaveRooflinePoint; to: WaveRooflinePoint; speedupX: number | null }> = [];
  for (const q of Object.keys(quantTotals)) {
    const group = points.filter((p) => p.quantKey === q);
    const frontier = group
      .filter(({ candidate }) => candidate.eligible && candidate.vram_peak_mib !== null)
      .sort((a, b) => a.candidate.vram_peak_mib! - b.candidate.vram_peak_mib! ||
        b.candidate.decode_tok_s! - a.candidate.decode_tok_s!);
    let peakDecode = 0;
    for (const point of frontier) {
      const decode = point.candidate.decode_tok_s!;
      if (decode > peakDecode) {
        point.isPareto = true;
        peakDecode = decode;
      }
    }

    const best = group
      .filter((p) => p.candidate.eligible && !p.candidate.control)
      .sort((a, b) => (b.candidate.decode_tok_s ?? 0) - (a.candidate.decode_tok_s ?? 0))[0];
    if (!best) continue;
    const comparison = best.candidate.stock_comparison;
    const ctrl = comparison && group.find((p) => p.waveId === best.waveId &&
      p.candidate.benchmark_provenance?.row === comparison.row && p.candidate.source === best.candidate.source &&
      p.candidate.id === comparison.candidate_id);
    if (ctrl && ctrl !== best) {
      const speedupX =
        ctrl.candidate.decode_tok_s && best.candidate.decode_tok_s
          ? Number((best.candidate.decode_tok_s / ctrl.candidate.decode_tok_s).toFixed(3))
          : null;
      matchedArrows.push({ quantKey: q, from: ctrl, to: best, speedupX });
    }
  }

  return {
    points,
    matchedArrows,
    ridgeX,
    thrRoofPath,
    thrFeasibleFill,
    ttftFloorPath,
    ttftFeasibleFill,
  };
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

export function labQueueSummary(snapshot: CockpitSnapshot | null) {
  const queue = snapshot?.loops.lab.queue;
  const depth = snapshot?.kpi.lab.queue_depth;
  // Older Managers can return HTTP 200 with receipts only. The KPI then counts
  // unresolved requests, including stored ones. Only the scheduler supplies both fields.
  const available =
    Array.isArray(queue?.devices) &&
    queue.shared_pending != null &&
    depth != null &&
    Number.isSafeInteger(depth) &&
    depth >= 0;
  return { available, label: available ? `Queue ${depth}` : 'Queue unavailable' };
}

export function isLabRequestBlocked(req: LabRequestSummary, point?: LiveBenchmarkPoint | null): boolean {
  const st = String(req.state ?? '').toLowerCase();
  const vd = String(req.verdict ?? '').toLowerCase();
  const out = String(req.outcome ?? '').toLowerCase();
  if (st === 'failed' || st === 'rejected' || st === 'blocked') return true;
  if (out === 'failed' || out === 'blocked' || out === 'error') return true;
  if (req.valid === false || req.report_valid === false || req.admission_ok === false) return true;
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
      directionHint: 'decode_rate · server_timings',
      condition: 'warm · post-1st-tok',
      refKeys: ['reference:decode_tokens_per_second', 'baseline:decode_tokens_per_second', 'reference:decode'],
    },
    {
      key: 'ttft',
      metricName: 'client_ttft_ms',
      directionHint: 'ttft · client_stream_first_token',
      condition: 'submit → 1st tok',
      refKeys: ['reference:client_ttft_ms', 'baseline:client_ttft_ms'],
    },
    {
      key: 'mem',
      metricName: 'cgroup_peak_memory_gib',
      directionHint: 'peak_memory · memory_pool: null',
      condition: 'cgroup v2 · swap=0',
      refKeys: [
        'reference:sampled_peak_memory_bytes',
        'reference:cgroup_peak_memory_bytes',
        'reference:peak_memory',
        'baseline:sampled_peak_memory_bytes',
        'reference:sampled_peak_memory_gib',
      ],
    },
    {
      key: 'quality',
      metricName: 'bit_exact_parity',
      directionHint: 'mandatory check',
      condition: 'greedy · flags off',
      refKeys: ['reference:bit_exact_parity', 'baseline:bit_exact_parity'],
    },
    {
      key: 'p99',
      metricName: 'p99_tail_latency_ms',
      directionHint: 'whole_request_latency · cold req #1',
      condition: 'client stream tail',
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

export function rsiConnectionLabel(
  status: CapabilityStatus | undefined,
  poll: { loading: boolean; error: string | null; paused: boolean },
) {
  if (poll.error) return status ? 'Last snapshot' : 'Unavailable';
  if (!status) return poll.loading ? 'Checking' : 'Unavailable';
  if (status === 'live') return poll.paused ? 'Paused' : 'Synced';
  if (status === 'degraded_file_fallback') return 'Saved snapshot';
  if (status === 'degraded_offline') return 'Offline';
  return 'Unavailable';
}

export type RsiConnectionLabel = ReturnType<typeof rsiConnectionLabel>;

const publishedText = (value: unknown) => typeof value === 'string' ? value.trim() : '';

export function rsiPublishedEvidence(rsi: CockpitSnapshot['loops']['rsi'] | undefined) {
  const diagnoses = (rsi?.diagnoses ?? []).flatMap((row) => {
    const text = publishedText(row.finding) || publishedText(row.summary) || publishedText(row.message);
    if (!text) return [];
    return [{
      key: publishedText(row.diagnosis_key) || publishedText(row.key),
      run: publishedText(row.run_id) || publishedText(row.runId),
      status: publishedText(row.status).replace(/[_-]/g, ' '),
      text,
    }];
  });
  const admissions = rsi?.raw_status?.plannerAdmissions;
  const findings = (Array.isArray(admissions) ? admissions : []).flatMap((admission) => {
    const tests: Array<{ run?: unknown; candidatePassed?: unknown } | null> =
      Array.isArray(admission?.tests) ? admission.tests : [];
    const change = publishedText(admission?.summary?.change);
    let result = publishedText(admission?.summary?.tests);
    // Older receipts carry per-run checks without the prose summary.
    const compared = tests.filter((test) => publishedText(test?.run) && (result || typeof test?.candidatePassed === 'boolean'));
    const runs = [...new Set(compared.map((test) => publishedText(test?.run)))];
    if (runs.length < 2) return [];
    if (!result) {
      const passed = compared.filter((test) => test?.candidatePassed === true).length;
      result = `The candidate planner passed ${passed} of ${compared.length} recorded workload checks.`;
    }
    return [{ key: publishedText(admission.receipt) || publishedText(admission.version), change, result, runs }];
  });
  const lab = rsi?.raw_status?.labDiagnosis as { requested?: unknown; completed?: unknown } | null | undefined;
  const hasDiagnoses = [rsi?.summary?.diagnosis_count, lab?.requested, lab?.completed].some(
    (count) => typeof count === 'number' && count > 0,
  );
  const diagnosesEmpty = rsi?.diagnoses?.length === 0 && !hasDiagnoses;
  const admissionsEmpty = Array.isArray(admissions) && admissions.length === 0;
  return { diagnoses, findings, diagnosesEmpty, admissionsEmpty };
}

export function extractRsiDeckModel(snapshot: CockpitSnapshot | null, current = true): RsiDeckModel {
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
      canAct: Boolean(current && approval && rsi?.operator_configured && rsi?.status === 'live'),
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
    operatorConfigured: current && Boolean(rsi?.operator_configured),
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
    case 'intent_spec': {
      const activeProfile = resolveActiveHardwareProfile(snapshot).profile;
      if (activeProfile.id === 'bluezone-sm89') {
        const quantLines = Object.entries(activeProfile.quantCeilings).map(
          ([q, spec], idx) =>
            `  ${idx + 1}. \`${q}\` Decode Ceiling: \`${spec.ceilingRangeLabel}\` (\`${activeProfile.peakBandwidthGBs} GB/s GDDR6X ÷ ~${spec.estActiveWeightGB} GB/tok\`)`,
        );
        return {
          kind,
          loopLabel: 'LOOP 1 · ROOFLINE TARGET SPECIFICATION (BLUEZONE sm_89)',
          accentColor: '#2563eb',
          filename: 'bluezone-sm89-target-spec.md',
          path: 'workspace/resources/bluezone-sm89-target-spec.md',
          schema: 'workspace.resource/benchmark_spec',
          sha256: 'bluezone-sm89',
          content: [
            '# Bluezone sm_89 Inference Roofline Target Specification',
            '',
            `- **Target Hardware**: ${activeProfile.hardwareLabel}`,
            `- **Active Model**: ${activeProfile.modelLabel}`,
            '- **Precision-Specific Theoretical Roofline Ceilings**:',
            ...quantLines,
            `  ${quantLines.length + 1}. Client TTFT Lower Bound: \`${activeProfile.ttftFloorMs.toFixed(1)} ms\` (\`sm_89\` Tensor Core compute floor + launch overhead)`,
            `  ${quantLines.length + 2}. Discrete VRAM Hard Guard: \`<= ${activeProfile.memoryCapValue.toLocaleString()} ${activeProfile.memoryCapUnit}\` per RTX 4080 SUPER card (explicitly NOT host x86-64 184 GiB DDR5 RAM)`,
            `  ${quantLines.length + 3}. Promotion Gates: Stage 1 + Parity (\`100%\` or bounded KL/perplexity), VRAM ≤ ${activeProfile.memoryCapValue.toLocaleString()} ${activeProfile.memoryCapUnit}, TTFT regression ≤ 5%, Pareto frontier`,
            '',
            '## Honesty & Verification Boundary',
            '- Implied bandwidth (`tok/s × active_weight_GB`) is explicitly distinguished from true total DRAM traffic (which requires hardware counters).',
            '- Pruned candidates and dropped combinations retain explicit `reason` and `tactic` provenance.',
          ].join('\n'),
        };
      }
      return {
        kind,
        loopLabel: 'LOOP 1 · ROOFLINE TARGET SPECIFICATION',
        accentColor: '#2563eb',
        filename: 'spark-target-spec.md',
        path: 'workspace/resources/spark-target-spec.md',
        schema: 'workspace.resource/benchmark_spec',
        sha256: String(snapshot?.live_benchmark.roofline.hardware_profile ?? 'hw/dgx-spark'),
        content: [
          '# DGX Spark GB10 Inference Roofline Target Specification',
          '',
          `- **Target Hardware**: ${snapshot?.live_benchmark.roofline.hardware_label ?? 'NVIDIA DGX Spark GB10'}`,
          '- **Theoretical Roofline Ceilings (100% Reference)**:',
          '  1. Decode Throughput Ceiling: `54.8 tok/s` (273.0 GB/s × 86% η_bus ÷ 4.28 GB/tok)',
          '  2. Client TTFT Floor: `102.0 ms` (`client_ttft_ms`, separated from `server_prompt_eval_ms` & `prefill_tokens_per_second`)',
          '  3. Peak Memory Hard Guard: `<= 108.0 GiB` container cgroup v2 `memory.peak`, `memory_pool: null`, `swap_bytes == 0` (`96.0 GiB` optimal)',
          '  4. Quality & Exactness: `100% Bit-Exact` greedy parity vs stock pinned reference arm',
          '  5. Cold-Start P99 Latency Floor: `14.5 ms` (request #1 tail stability)',
          '',
          '## Honesty & Verification Boundary',
          '- Simulated or uncollected metrics (`measurement_status != "measured"`, `value: null`) remain explicitly unmeasured (`N/A`) and are never plotted as `0`.',
          '- Even when a candidate fails a hard guard, sealed Lab evidence retains `report_valid: true` while recording `outcome: "failed"`.',
        ].join('\n'),
      };
    }
    case 'intent_contract': {
      const activeContract = snapshot?.loops.factory.active_contract;
      return {
        kind,
        loopLabel: 'LOOP 1 · INTENT COMPILER SNAPSHOT',
        accentColor: '#2563eb',
        filename: activeContract?.filename ?? `${lineage?.intent_run_id ?? 'intent'}-contract.json`,
        path: activeContract
          ? `${activeContract.source}/${activeContract.intent_id}/${activeContract.filename}`
          : `factory-intent/${lineage?.intent_run_id ?? 'latest'}/intent.json`,
        schema: activeContract?.schema ?? 'intent.contract/2',
        sha256: String((lineage?.intent as Record<string, unknown> | null)?.contract_sha256 ?? activeContract?.intent_id ?? lineage?.intent_run_id ?? 'none'),
        content:
          activeContract?.content ??
          JSON.stringify(
            lineage?.intent ?? snapshot?.loops.factory.intents?.[0] ?? { status: 'no_intent_recorded', task_id: taskId },
            null,
            2,
          ),
      };
    }
    case 'plan_json': {
      const activeGraph = snapshot?.loops.factory.active_graph;
      const planId = activeGraph?.plan_id ?? lineage?.plan_id ?? point?.plan_id ?? 'plan';
      return {
        kind,
        loopLabel: 'LOOP 1 · PLANNER TASKGRAPH SNAPSHOT',
        accentColor: '#2563eb',
        filename: `${planId}-graph.json`,
        path: `factory-planner/${planId}/graph.json`,
        schema: activeGraph?.schema ?? 'factory.plan/1',
        sha256: String(planId || 'none'),
        content: JSON.stringify(
          activeGraph ?? lineage?.plan ?? snapshot?.loops.factory.plans?.[0] ?? { status: 'no_plan_recorded', task_id: taskId },
          null,
          2,
        ),
      };
    }
    case 'tlc_proof': {
      const planObj = (lineage?.plan ?? snapshot?.loops.factory.plans?.[0] ?? {}) as Record<string, unknown>;
      const tlcRate = snapshot?.kpi.factory.tlc_pass_rate;
      return {
        kind,
        loopLabel: 'LOOP 1 · PLANNER TLC FORMAL VERIFICATION LOG',
        accentColor: '#2563eb',
        filename: `${lineage?.plan_id ?? point?.plan_id ?? 'plan'}-tlc-verification.log`,
        path: `factory-planner/${lineage?.plan_id ?? point?.plan_id ?? 'latest'}/tlc-verification.log`,
        schema: 'factory.tlc-verification/1',
        sha256: String(lineage?.plan_id ?? point?.plan_id ?? 'none'),
        content: [
          `# Planner Formal Verification Summary`,
          `plan_id: ${String(planObj.id ?? lineage?.plan_id ?? point?.plan_id ?? 'none')}`,
          `state: ${String(planObj.state ?? 'recorded')}`,
          `tlc_pass_rate: ${typeof tlcRate === 'number' ? `${(tlcRate * 100).toFixed(1)}%` : 'N/A'}`,
          `checks: [static_plan_checks, 2_pass_tlc_safety, delivery_reachability]`,
          ``,
          JSON.stringify(planObj, null, 2),
        ].join('\n'),
      };
    }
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

// =========================================================================
// Issue #258: Continuous Run Schedule & Multi-Run Hill-Climb Trajectory Model
// =========================================================================

export interface ContinuousRunScheduleStep {
  iteration: number;
  parentWinner: string | null;
  deliveriesBudget: number;
  cumulativeDeliveries: number;
  carryoverNote: string;
}

export function buildContinuousRunSchedule(params: {
  iterationsK: number;
  deliveriesPerRun: number;
  carryOverBest: boolean;
  initialParentWinner?: string | null;
}): ContinuousRunScheduleStep[] {
  const rawK = Number.isFinite(params.iterationsK) ? params.iterationsK : 8;
  const rawN = Number.isFinite(params.deliveriesPerRun) ? params.deliveriesPerRun : 32;
  const k = Math.max(1, Math.min(20, Math.round(rawK)));
  const n = Math.max(1, Math.min(256, Math.round(rawN)));
  const initParent = params.initialParentWinner?.trim() || null;
  const steps: ContinuousRunScheduleStep[] = [];
  for (let i = 1; i <= k; i += 1) {
    const parentWinner = i === 1 ? initParent : params.carryOverBest ? 'latest' : initParent;
    steps.push({
      iteration: i,
      parentWinner,
      deliveriesBudget: n,
      cumulativeDeliveries: i * n,
      carryoverNote:
        i === 1
          ? initParent
            ? `Anchored to ${initParent}`
            : 'Anchored to stock baseline'
          : params.carryOverBest
            ? 'parent_winner = latest (carry over best)'
            : initParent
              ? `Fixed start (${initParent})`
              : 'Independent baseline run',
    });
  }
  return steps;
}

export interface HillClimbRunPoint {
  iterationIndex: number;
  waveId: string;
  label: string;
  shortTag: string;
  campaignGroup: string | null;
  targetProfile: string;
  model: string;
  dimensionShape: string;
  parentWinner: string | null;
  deliveriesStep: number;
  cumulativeDeliveries: number;
  evaluatedCount: number;
  isMeasured: boolean;
  bestCandidateId: string | null;
  bestQuant: string | null;
  bestDecodeTokS: number | null;
  deltaDecodeTokS: number | null;
  bestSpeedupX: number | null;
  bestVramMib: number | null;
  paretoVramGainMib: number | null;
  vramHeadroomPct: number | null;
  ccActions: CdrWaveCcAction[];
  irArtifacts: CdrWaveArtifactRef[];
  reportArtifacts: CdrWaveArtifactRef[];
}

export interface HillClimbTrajectoryData {
  profile: HardwareModelProfileSpec;
  points: HillClimbRunPoint[];
  measuredPoints: HillClimbRunPoint[];
  totalCumulativeDeliveries: number;
  peakDecodeTokS: number | null;
  totalDecodeGainTokS: number | null;
  peakSpeedupX: number | null;
  bestParetoVramGainMib: number | null;
}

function deriveShortRunTag(waveId: string, idx: number): string {
  const m5 = waveId.match(/run(\d+)-(\d+)/i);
  if (m5) return `Run ${m5[1]}.${m5[2]}`;
  if (/overnight-bigjump/i.test(waveId)) return 'BigJump';
  if (/e2e-user-prompt/i.test(waveId)) return 'E2E Proof';
  if (/run6/i.test(waveId)) return 'Run 6';
  if (/run5/i.test(waveId)) return 'Run 5';
  if (/^run[A-C]$/i.test(waveId)) return waveId;
  return `Iter ${idx}`;
}

/**
 * Builds the data-driven multi-run hill-climb trajectory from live wave records
 * (zero hardcoded Spark/MiMo values; works for bluezone-sm89 + Granite-4.0-H-Tiny
 * and any registered target_profile).
 */
export function buildHillClimbTrajectory(
  waves: CdrWaveSummary[],
  profile: HardwareModelProfileSpec,
): HillClimbTrajectoryData {
  const activeWaves = waves.filter((wave) => matchesBenchmarkScope(wave, profile));
  let runningDeliveries = 0;
  let prevMeasuredDecode: number | null = null;
  let firstMeasuredDecode: number | null = null;
  let peakDecode: number | null = null;
  let peakSpeedup: number | null = null;
  let bestParetoGain: number | null = null;

  const capMib = profile.memoryCapUnit === 'MiB' ? profile.memoryCapValue : profile.memoryCapValue * 1024;
  const points: HillClimbRunPoint[] = [];

  for (let idx = 0; idx < activeWaves.length; idx += 1) {
    const w = activeWaves[idx];
    const stepDeliv =
      w.evaluated_count > 0
        ? w.evaluated_count
        : typeof w.planned_deliveries === 'number' && w.planned_deliveries > 0
          ? w.planned_deliveries
          : Math.max(0, w.total_candidates);
    runningDeliveries += stepDeliv;
    const isMeasured = typeof w.best_decode_tok_s === 'number' && w.best_decode_tok_s > 0;
    const dec = isMeasured ? w.best_decode_tok_s! : null;
    const deltaDec =
      typeof w.delta_decode_tok_s === 'number'
        ? w.delta_decode_tok_s
        : dec !== null && prevMeasuredDecode !== null
          ? Number((dec - prevMeasuredDecode).toFixed(2))
          : null;

    if (dec !== null) {
      if (firstMeasuredDecode === null) firstMeasuredDecode = dec;
      prevMeasuredDecode = dec;
      if (peakDecode === null || dec > peakDecode) peakDecode = dec;
    }
    if (typeof w.best_speedup_x === 'number' && (peakSpeedup === null || w.best_speedup_x > peakSpeedup)) {
      peakSpeedup = w.best_speedup_x;
    }
    const paretoGain =
      typeof w.pareto_vram_gain_mib === 'number'
        ? w.pareto_vram_gain_mib
        : typeof w.stock_baseline_vram_mib === 'number' && typeof w.best_vram_mib === 'number'
          ? Number((w.stock_baseline_vram_mib - w.best_vram_mib).toFixed(1))
          : null;
    if (paretoGain !== null && (bestParetoGain === null || paretoGain > bestParetoGain)) {
      bestParetoGain = paretoGain;
    }
    const vramHeadroomPct =
      typeof w.best_vram_mib === 'number' && capMib > 0
        ? Number((((capMib - w.best_vram_mib) / capMib) * 100).toFixed(1))
        : null;

    points.push({
      iterationIndex: idx + 1,
      waveId: w.wave_id,
      label: w.label || w.wave_id,
      shortTag: deriveShortRunTag(w.wave_id, idx + 1),
      campaignGroup: w.campaign_group ?? null,
      targetProfile: w.target_profile,
      model: w.model,
      dimensionShape: w.dimension_shape || '—',
      parentWinner: w.parent_winner,
      deliveriesStep: stepDeliv,
      cumulativeDeliveries: runningDeliveries,
      evaluatedCount: w.evaluated_count,
      isMeasured,
      bestCandidateId: w.best_candidate_id,
      bestQuant: w.best_quant,
      bestDecodeTokS: dec,
      deltaDecodeTokS: deltaDec,
      bestSpeedupX: w.best_speedup_x,
      bestVramMib: w.best_vram_mib,
      paretoVramGainMib: paretoGain,
      vramHeadroomPct,
      ccActions: w.cc_actions ?? [],
      irArtifacts: w.ir_artifacts ?? [],
      reportArtifacts: w.report_artifacts ?? [],
    });
  }

  const measuredPoints = points.filter((p) => p.isMeasured);
  const totalDecodeGainTokS =
    peakDecode !== null && firstMeasuredDecode !== null
      ? Number((peakDecode - firstMeasuredDecode).toFixed(2))
      : null;

  return {
    profile,
    points,
    measuredPoints,
    totalCumulativeDeliveries: runningDeliveries,
    peakDecodeTokS: peakDecode,
    totalDecodeGainTokS,
    peakSpeedupX: peakSpeedup,
    bestParetoVramGainMib: bestParetoGain,
  };
}

// =========================================================================
// Issue #453 & #471: Human-Readable Labels, TaskGraph Layout & Primary Model Ordering
// =========================================================================

const MONTHS_SHORT = ['Jan', 'Feb', 'Mar', 'Apr', 'May', 'Jun', 'Jul', 'Aug', 'Sep', 'Oct', 'Nov', 'Dec'];

function formatCompactUtcStamp(stamp: string): string | null {
  const m = /^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})Z$/.exec(stamp);
  if (!m) return null;
  const mon = MONTHS_SHORT[Number(m[2]) - 1];
  if (!mon) return null;
  return `${mon} ${Number(m[3])} ${m[4]}:${m[5]}`;
}

export function cleanModelDisplayName(rawModel?: string | null): string | null {
  const s = (rawModel ?? '').trim();
  if (!s || s.toLowerCase() === 'unknown' || s === '—') return null;
  const tail = s.includes('/') ? s.split('/').pop() ?? s : s;
  if (/granite[-_. ]*4\.0[-_. ]*h[-_. ]*tiny/i.test(tail)) return 'Granite-4.0-H-Tiny';
  if (/lfm2\.?5[-_. ]*24b/i.test(tail)) return 'LFM2.5-24B-A2B';
  if (/mimo/i.test(tail)) return 'MiMo-V2-Flash';
  return tail.replace(/\.gguf$/i, '');
}

export function formatDimensionShape(shape?: string | { C: number; D: number; R: number } | null): string | null {
  if (!shape) return null;
  if (typeof shape === 'string') {
    const clean = shape.trim();
    return clean && clean !== '—' ? clean : null;
  }
  if (typeof shape.C === 'number' && typeof shape.D === 'number' && typeof shape.R === 'number') {
    return `${shape.C}×${shape.D}×${shape.R}`;
  }
  return null;
}

export function sortModelsForTargetProfile(
  models: CockpitModelEntry[],
  targetProfile: HardwareProfileId,
): CockpitModelEntry[] {
  const rankModel = (m: CockpitModelEntry): number => {
    const hay = `${m.model_id} ${m.label}`.toLowerCase();
    const isTinySmoke = /(?:^|[-_/\s])(?:350m|draft|stories260k)(?:$|[-_/\s])/.test(hay);
    if (isTinySmoke) return 90;
    if (targetProfile === 'bluezone-sm89') {
      if (hay.includes('granite-4.0-h-tiny')) return 0;
      if (hay.includes('lfm2.5-24b')) return 1;
    } else if (targetProfile === 'spark-gb10') {
      if (hay.includes('mimo')) return 0;
      if (hay.includes('glm-4.5') || hay.includes('gpt-oss')) return 1;
    }
    return m.source?.startsWith('registered') ? 2 : 5;
  };
  return [...models].sort((a, b) => {
    const diff = rankModel(a) - rankModel(b);
    if (diff !== 0) return diff;
    return a.label.localeCompare(b.label);
  });
}

export function formatHumanCampaignLabel(campaign: Partial<ContinuousRunCampaign> | null | undefined): string {
  if (!campaign) return 'Campaign';
  const model =
    cleanModelDisplayName(campaign.model_id) ??
    cleanModelDisplayName(campaign.pack_id) ??
    (campaign.target_profile === 'bluezone-sm89'
      ? 'Bluezone SM89'
      : campaign.target_profile === 'spark-gb10'
        ? 'DGX Spark GB10'
        : campaign.target_profile || 'Campaign');
  const parts: string[] = [model];
  if (typeof campaign.current_iteration === 'number' && campaign.current_iteration > 0) {
    const k = typeof campaign.iterations_k === 'number' && campaign.iterations_k > 0 ? `/${campaign.iterations_k}` : '';
    parts.push(`Iter ${campaign.current_iteration}${k}`);
  } else if (typeof campaign.iterations_k === 'number' && campaign.iterations_k > 0) {
    parts.push(`${campaign.iterations_k} iters`);
  }
  const shape = formatDimensionShape(campaign.dimension_shape);
  if (shape) parts.push(shape);
  if (typeof campaign.deliveries_per_run === 'number' && campaign.deliveries_per_run > 0) {
    parts.push(`${campaign.deliveries_per_run} deliveries`);
  }
  return parts.join(' · ');
}

export function formatHumanWaveLabel(
  wave: Partial<Pick<CdrWaveSummary, 'wave_id' | 'label' | 'model' | 'dimension_shape' | 'planned_deliveries' | 'total_candidates' | 'evaluated_count'>>,
): string {
  const wid = (wave.wave_id ?? '').trim();
  const model = cleanModelDisplayName(wave.model);
  const shape = formatDimensionShape(wave.dimension_shape);
  const deliveries = wave.planned_deliveries ?? wave.total_candidates ?? wave.evaluated_count;
  const guiMatch = /^gui-wave-crun-[a-f0-9]+-iter(\d+)(?:-batch(\d+))?/i.exec(wid);
  if (guiMatch) {
    const parts: string[] = [model ?? 'Wave'];
    parts.push(`Iter ${guiMatch[1]}`);
    if (guiMatch[2]) parts.push(`Batch ${guiMatch[2]}`);
    if (shape) parts.push(shape);
    if (typeof deliveries === 'number' && deliveries > 0) parts.push(`${deliveries} deliveries`);
    return parts.join(' · ');
  }
  const baseLabel = (wave.label ?? '').trim();
  if (baseLabel && baseLabel !== wid && !/^gui-wave-crun-/i.test(baseLabel)) {
    return baseLabel;
  }
  if (model && (shape || (typeof deliveries === 'number' && deliveries > 0))) {
    const parts: string[] = [model];
    if (shape) parts.push(shape);
    if (typeof deliveries === 'number' && deliveries > 0) parts.push(`${deliveries} deliveries`);
    return parts.join(' · ');
  }
  return formatHumanMachineId(wid || baseLabel, { fallback: 'Wave' });
}

export function formatHumanMachineId(
  rawId?: string | null,
  options?: { model?: string | null; kind?: 'intent' | 'plan' | 'run' | 'task' | 'lab' | 'campaign'; fallback?: string },
): string {
  const s = (rawId ?? '').trim();
  if (!s || s === '—' || s === 'pending' || s === 'unassigned') {
    return options?.fallback ?? 'None recorded';
  }
  const unprefixed = s.includes(':') ? s.slice(s.indexOf(':') + 1) : s;
  const model = cleanModelDisplayName(options?.model);

  const guiWave = /^gui-wave-crun-[a-f0-9]+-iter(\d+)(?:-batch(\d+))?(?:-(plan|intent)-(\d{8}T\d{6}Z)-[a-f0-9]+)?$/i.exec(unprefixed);
  if (guiWave) {
    const parts: string[] = [model ?? 'Wave'];
    parts.push(`Iter ${guiWave[1]}`);
    if (guiWave[2]) parts.push(`Batch ${guiWave[2]}`);
    if (guiWave[3]) parts.push(guiWave[3].toLowerCase() === 'plan' ? 'Plan' : 'Intent');
    const stamp = guiWave[4] ? formatCompactUtcStamp(guiWave[4]) : null;
    if (stamp) parts.push(stamp);
    return parts.join(' · ');
  }

  const timed = /^(plan|intent)-(\d{8}T\d{6}Z)-([a-f0-9]{4,})$/i.exec(unprefixed);
  if (timed) {
    const prefix = timed[1].toLowerCase() === 'plan' ? 'Compiled Plan' : 'Compiled Intent';
    const stamp = formatCompactUtcStamp(timed[2]);
    return stamp ? `${prefix} · ${stamp}` : `${prefix} #${timed[3].slice(0, 6)}`;
  }

  const labreq = /^labreq-([a-f0-9]{6,})$/i.exec(unprefixed);
  if (labreq) {
    return `Lab Verification #${labreq[1].slice(0, 6)}`;
  }

  const crun = /^crun-([a-f0-9]{6,})$/i.exec(unprefixed);
  if (crun) {
    return model ? `${model} Campaign #${crun[1].slice(0, 6)}` : `Campaign #${crun[1].slice(0, 6)}`;
  }

  const ccingest = /^ccingest-([a-f0-9]{6,})$/i.exec(unprefixed);
  if (ccingest) {
    return `CC Ingestion #${ccingest[1].slice(0, 6)}`;
  }

  const attempt = /^attempt-([a-f0-9]{6,})$/i.exec(unprefixed);
  if (attempt) {
    return `Attempt #${attempt[1].slice(0, 6)}`;
  }

  if (/^[a-z0-9][a-z0-9_-]{2,}$/i.test(unprefixed)) {
    const tokens = unprefixed
      .replace(/-[a-f0-9]{10,}$/i, '')
      .split(/[-_]+/)
      .filter(Boolean)
      .slice(0, 5)
      .map((tok) => {
        if (/^(cuda|gpu|cpu|arm64|arm|sm89|tlc|cdr|kv|vram|gguf|q4|q2|e2e|cc|rsi|oci|m2)$/i.test(tok)) {
          return tok.toUpperCase();
        }
        return tok.charAt(0).toUpperCase() + tok.slice(1);
      });
    if (tokens.length > 0) return tokens.join(' ');
  }

  return unprefixed.length > 44 ? `${unprefixed.slice(0, 40)}…` : unprefixed;
}

export function formatHumanLabRequestLabel(
  item: Pick<LabRequestSummary, 'request_id' | 'task_id' | 'package_id' | 'candidate_id'>,
  matchedPoint?: LiveBenchmarkPoint | null,
): string {
  const parts: string[] = [];
  if (matchedPoint?.generation_label) {
    parts.push(matchedPoint.generation_label);
  }
  const taskLabel = item.task_id
    ? formatHumanMachineId(item.task_id, { model: matchedPoint?.model ?? null, kind: 'task' })
    : item.candidate_id
      ? formatHumanMachineId(item.candidate_id)
      : null;
  if (taskLabel && taskLabel !== 'None recorded') {
    parts.push(taskLabel);
  }
  if (parts.length > 0) return parts.join(' · ');
  return formatHumanMachineId(item.request_id, { kind: 'lab', fallback: 'Lab Verification' });
}

export interface TaskGraphLayoutNode {
  node: CompiledTaskGraphNode;
  layer: number;
  row: number;
  x: number;
  y: number;
  width: number;
  height: number;
}

export interface TaskGraphLayoutEdge {
  fromId: string;
  toId: string;
  x1: number;
  y1: number;
  x2: number;
  y2: number;
}

export interface TaskGraphLayoutResult {
  width: number;
  height: number;
  nodes: TaskGraphLayoutNode[];
  edges: TaskGraphLayoutEdge[];
}

export function layoutTaskGraphNodes(graph: ActiveTaskGraphPayload | null | undefined): TaskGraphLayoutResult {
  const rawNodes = graph?.nodes ?? [];
  if (rawNodes.length === 0) {
    return { width: 560, height: 140, nodes: [], edges: [] };
  }
  const byId = new Map(rawNodes.map((n) => [n.node_id, n]));
  const depthMemo = new Map<string, number>();
  const visiting = new Set<string>();

  const computeDepth = (id: string): number => {
    const cached = depthMemo.get(id);
    if (cached !== undefined) return cached;
    if (visiting.has(id)) return 0;
    visiting.add(id);
    const node = byId.get(id);
    let maxParent = -1;
    for (const dep of node?.depends_on ?? []) {
      if (byId.has(dep)) {
        maxParent = Math.max(maxParent, computeDepth(dep));
      }
    }
    visiting.delete(id);
    const depth = maxParent + 1;
    depthMemo.set(id, depth);
    return depth;
  };

  const layers = new Map<number, CompiledTaskGraphNode[]>();
  for (const node of rawNodes) {
    const layer = computeDepth(node.node_id);
    const bucket = layers.get(layer) ?? [];
    bucket.push(node);
    layers.set(layer, bucket);
  }

  const sortedLayerKeys = [...layers.keys()].sort((a, b) => a - b);
  const nodeW = 148;
  const nodeH = 54;
  const colGap = 44;
  const rowGap = 16;
  const padX = 16;
  const padY = 16;

  const maxRows = Math.max(1, ...sortedLayerKeys.map((k) => (layers.get(k) ?? []).length));
  const totalHeight = padY * 2 + maxRows * nodeH + Math.max(0, maxRows - 1) * rowGap;
  const totalWidth = Math.max(
    560,
    padX * 2 + sortedLayerKeys.length * nodeW + Math.max(0, sortedLayerKeys.length - 1) * colGap,
  );

  const positioned: TaskGraphLayoutNode[] = [];
  const posById = new Map<string, TaskGraphLayoutNode>();

  sortedLayerKeys.forEach((layerKey, colIdx) => {
    const bucket = layers.get(layerKey) ?? [];
    const colHeight = bucket.length * nodeH + Math.max(0, bucket.length - 1) * rowGap;
    const startY = Math.round((totalHeight - colHeight) / 2);
    const x = padX + colIdx * (nodeW + colGap);
    bucket.forEach((node, rowIdx) => {
      const y = startY + rowIdx * (nodeH + rowGap);
      const item: TaskGraphLayoutNode = { node, layer: layerKey, row: rowIdx, x, y, width: nodeW, height: nodeH };
      positioned.push(item);
      posById.set(node.node_id, item);
    });
  });

  const edges: TaskGraphLayoutEdge[] = [];
  for (const target of positioned) {
    for (const depId of target.node.depends_on) {
      const src = posById.get(depId);
      if (!src) continue;
      edges.push({
        fromId: src.node.node_id,
        toId: target.node.node_id,
        x1: src.x + src.width,
        y1: src.y + Math.round(src.height / 2),
        x2: target.x - 4,
        y2: target.y + Math.round(target.height / 2),
      });
    }
  }

  return { width: totalWidth, height: totalHeight, nodes: positioned, edges };
}

export function describeWaveErrorRemediation(params: {
  stage?: string | null;
  errorId?: string | null;
  reason?: string | null;
  exitCode?: number | null;
}): string | null {
  const stage = (params.stage ?? '').toLowerCase();
  const errorId = (params.errorId ?? '').toLowerCase();
  const reason = (params.reason ?? '').toLowerCase();
  const exitCode = params.exitCode;

  if (errorId === 'worker_exited' && exitCode === -15) {
    return 'Fix hint: Worker stopped via SIGTERM (exit -15), usually from a server restart or manual stop. Safe to relaunch.';
  }
  if (errorId === 'intent_clarification_required' || reason.includes('clarification') || reason.includes('mismatches target')) {
    return 'Fix hint: Prompt quant/model wording conflicted with the pinned target profile. Keep Advanced Quant on Auto and avoid contradicting the selected Model in the prompt.';
  }
  if (errorId.startsWith('unclassified-') || reason.includes('unclassified wave error')) {
    if (stage === 'intent') {
      return 'Fix hint: Failed during Stage 1 (Intent Compiler). Most commonly caused by prompt/quant mismatch with the target profile or ontology check — keep Advanced Quant on Auto and check intent-*/status.json.';
    }
    if (stage === 'planner') {
      return 'Fix hint: Failed during Stage 2 (Planner). Check FACTORY_JAVA, FACTORY_TLA2TOOLS, and Model Endpoint reachability via Connect Lab.';
    }
    if (stage === 'setup' || stage === 'source') {
      return 'Fix hint: Failed during wave setup before Intent Compiler. Verify the selected model GGUF is staged locally, stock llama-server binary exists, and GPU locks are free.';
    }
    if (stage === 'lab') {
      return 'Fix hint: Failed during Loop 2 Lab handoff/verification. Open Connect Lab in the top bar and click Test Connection.';
    }
    return 'Fix hint: Check worker.log in the wave directory and verify Lab + Model endpoint health via Connect Lab.';
  }
  return null;
}
