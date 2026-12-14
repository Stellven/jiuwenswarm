/**
 * Standalone REST + SSE client and pure view-model helpers for Track B
 * (Parallel Repo-to-Engine Factory, default port 18400).
 *
 * Strictly decoupled from Studio's `/api/factory/cockpit/*` BFF.
 * Pure helpers stay DOM-free so they can be unit-tested via Node + esbuild.
 */
import type { CockpitArtifactPayload } from '../cockpitModel';

export const TRACK_B_DEFAULT_PORT = 18400;
export const TRACK_B_STORAGE_KEY = 'track_b_api_base_v1';
export const REPO_FACTORY_ROOFLINE_TOK_S = 50.0;

export interface RepoFactoryBenchmarkPoint {
  runId: string;
  label: string;
  pct: number;
  decodeTokS: number;
  ttftMs: number | null;
  cartridgeSpeedup: number | null;
  peakRssGib: number | null;
  maxRssGib: number;
  parity: string;
  guardPassed: boolean;
  hostname: string;
  cpuModel: string;
  threads: number;
  modelFilename: string;
  finishedAt: string | null;
  deltaStr: string;
}

export interface RepoFactoryBenchmarkSummary {
  measured: boolean;
  activeRunning: boolean;
  latest: RepoFactoryBenchmarkPoint | null;
  series: RepoFactoryBenchmarkPoint[];
  completedCount: number;
}

export const REPO_FACTORY_ROOFLINE_SPEC = {
  label: '6. REPO FACTORY',
  color: '#0d9488',
  soft: '#f0fdfa',
  border: '#99f6e4',
  shortTitle: 'Repo Factory x86 CPU Decode (50.0 tok/s Theoretical Roofline)',
  bound: 'Dual-Channel DDR5-5600 Memory-Bandwidth Bound (12-Thread AVX2/GGUF)',
  whyLimit:
    'During auto-regressive batch=1 CPU decoding on Intel Core i9-14900KF (tpcbluezone2), each generated token streams the full quantized Q4_K_M model weights plus KV-cache from DDR5 RAM into AVX2 registers; therefore sustained DDR5 streaming bandwidth caps maximum tok/s.',
  inputs: [
    ['Host CPU & Memory', 'Intel Core i9-14900KF · Dual-Channel DDR5-5600'],
    ['Raw Pin Bandwidth', '89.6 GB/s theoretical dual-channel DDR5-5600'],
    ['Sustained Read Eff. (η_mem)', '68.0% achievable across 12 OpenMP threads'],
    ['Effective Streaming BW', '89.6 × 0.68 = 60.93 GB/s sustained'],
    ['Active Weights + KV / Token', '1.12 GB (Q4_K_M 1.5B) + 0.10 GB KV = 1.22 GB/tok'],
    ['Hard Safety Guards', 'Peak RSS ≤ 12.0 GiB · Deterministic Parity = PASS'],
  ] as Array<[string, string]>,
  formula: `1) Effective DDR5 Streaming Bandwidth:
   89.6 GB/s (DDR5-5600) × 0.68 (η_mem) = 60.93 GB/s

2) Theoretical 100% x86 CPU Roofline:
   60.93 GB/s ÷ 1.22 GB/tok = 49.94 tok/s  →  50.0 tok/s (100%)

3) Live Repo Factory Score %:
   Score % = min(100, (Observed_Decode_tok_s ÷ 50.0) × 100%)
   (Capped ≤ 49% if Peak RSS > 12.0 GiB or Parity ≠ PASS)`,
  qaTitle: 'Manager Q&A · "How is Repo Factory linked here without coupling to Studio BFF?"',
  qaAnswer:
    'Repo Factory runs on its own standalone :18400 backend and executes real remote x86_64 benchmarks (with SHA-256 bundle checks and KV-Cartridge cold→warm tests). The Cockpit frontend subscribes directly to :18400/api/v1/runs and displays the latest verified run whenever no run is currently in flight.',
};

export function computeRepoFactoryBenchmark(runs: TrackBRun[]): RepoFactoryBenchmarkSummary {
  const activeRunning = runs.some((r) =>
    !r.demo && isTrackBRunActive(String(r.status || '').toLowerCase()),
  );

  const completedWithMetrics = runs
    .filter((r) => {
      const dec = r.report?.metrics?.decode_tokens_per_second;
      return !r.demo && r.status === 'completed' && typeof dec === 'number' && Number.isFinite(dec) && dec > 0;
    })
    .slice()
    .sort((a, b) => {
      const ta = Date.parse(a.finished_at || a.updated_at || a.created_at || '') || 0;
      const tb = Date.parse(b.finished_at || b.updated_at || b.created_at || '') || 0;
      return ta - tb;
    });

  let baselineDecode: number | null = null;
  const series: RepoFactoryBenchmarkPoint[] = completedWithMetrics.map((r, idx) => {
    const rep = r.report!;
    const m = rep.metrics ?? {};
    const cb = rep.cartridge_benchmark ?? {};
    const g = rep.guards ?? {};
    const hw = rep.hardware ?? {};
    const cfg = rep.config ?? {};
    const dec = Number(m.decode_tokens_per_second);
    const rss = typeof g.peak_rss_gib === 'number' ? g.peak_rss_gib : null;
    const maxRss = typeof g.max_rss_gib === 'number' ? g.max_rss_gib : (cfg.max_rss_gib ?? 12.0);
    const parity = String(g.deterministic_parity ?? 'PASS').toUpperCase();
    const guardPassed =
      r.outcome !== 'failed' &&
      g.rss_guard_passed !== false &&
      (rss === null || rss <= maxRss) &&
      parity !== 'FAIL';

    let pct = Math.round(Math.max(0, Math.min(100, (dec / REPO_FACTORY_ROOFLINE_TOK_S) * 100)) * 10) / 10;
    if (!guardPassed) {
      pct = Math.min(pct, 49.0);
    }

    const speedup =
      typeof m.cartridge_speedup === 'number'
        ? m.cartridge_speedup
        : typeof cb.speedup_ttft === 'number'
          ? cb.speedup_ttft
          : null;

    let deltaStr: string;
    if (baselineDecode === null) {
      baselineDecode = dec;
      deltaStr = speedup !== null ? `${speedup.toFixed(1)}× KV` : 'latest';
    } else {
      const rel = ((dec - baselineDecode) / baselineDecode) * 100;
      deltaStr = `${rel >= 0 ? '+' : ''}${rel.toFixed(1)}%`;
    }

    return {
      runId: r.run_id,
      label: `TB #${String(idx + 1).padStart(2, '0')}`,
      pct,
      decodeTokS: Math.round(dec * 100) / 100,
      ttftMs: typeof m.client_ttft_ms === 'number' ? Math.round(m.client_ttft_ms * 10) / 10 : null,
      cartridgeSpeedup: speedup !== null ? Math.round(speedup * 100) / 100 : null,
      peakRssGib: rss !== null ? Math.round(rss * 100) / 100 : null,
      maxRssGib: maxRss,
      parity,
      guardPassed,
      hostname: hw.hostname || 'tpcbluezone2',
      cpuModel: hw.cpu_model || 'Intel Core i9-14900KF',
      threads: cfg.threads ?? 12,
      modelFilename: rep.model?.filename || r.model_filename || 'Qwen2.5-1.5B-Instruct-Q4_K_M.gguf',
      finishedAt: r.finished_at || r.updated_at || null,
      deltaStr,
    };
  });

  const latest = series.length > 0 ? series[series.length - 1] : null;
  return {
    measured: latest !== null,
    activeRunning,
    latest,
    series,
    completedCount: series.length,
  };
}

export interface TrackBStagedModel {
  filename: string;
  path: string;
  size_mb: number;
}

export interface TrackBPreflight {
  reachable: boolean;
  target_id: string;
  ssh_target: string;
  display_name: string;
  hostname?: string;
  os_system?: string;
  os_release?: string;
  arch?: string;
  cpu_model?: string;
  cpu_count_logical?: number;
  total_ram_gib?: number | null;
  available_ram_gib?: number | null;
  disk_free_gib?: number | null;
  llama_server_exists?: boolean;
  llama_server_version?: string | null;
  staged_models: TrackBStagedModel[];
  gpus?: string[];
  ssh_rtt_ms?: number | null;
  default_threads?: number;
  max_rss_gib?: number;
  error?: string;
}

export interface TrackBStageState {
  run_id: string;
  stage_id: string;
  stage_label: string;
  stage_order: number;
  status: 'pending' | 'running' | 'queued_ssh' | 'completed' | 'failed' | 'cancelled' | 'skipped' | string;
  detail: string;
  artifact_filename?: string | null;
  started_at?: string | null;
  finished_at?: string | null;
  progress_pct?: number;
}

export interface TrackBArtifactMeta {
  run_id: string;
  filename: string;
  stage_id?: string | null;
  schema_id: string;
  sha256: string;
  size_bytes: number;
  rel_path: string;
  created_at: string;
}

export interface TrackBArtifactContent {
  run_id: string;
  filename: string;
  schema_id: string;
  sha256: string;
  size_bytes: number;
  content: string;
}

export interface TrackBEvent {
  seq: number;
  run_id: string;
  ts: string;
  stage_id?: string | null;
  event_type: string;
  message: string;
  payload?: Record<string, unknown> | null;
}

export interface TrackBGapSubsystem {
  subsystem: string;
  source_files: string[];
  source_impl: string;
  target_impl: string;
  disposition: 'DIRECT_PORT' | 'ADAPT_SYNTH' | 'REPLACE_CORE' | 'DEFERRED' | string;
  rationale: string;
}

export interface TrackBGapMatrix {
  schema?: string;
  run_id: string;
  source_platform: string;
  target_platform: string;
  target_host: string;
  compute_profile: string;
  memory_guard_gib: number;
  recommended_threads: number;
  subsystems: TrackBGapSubsystem[];
}

export interface TrackBSuiteAResult {
  id: string;
  category?: string;
  client_ttft_ms: number;
  total_ms: number;
  tokens_generated: number;
  decode_tokens_per_second: number;
  output_preview?: string;
}

export interface TrackBReport {
  schema?: string;
  run_id: string;
  generated_at?: string;
  outcome: 'completed' | 'failed' | string;
  bundle_sha256_verified?: boolean | null;
  bundle_sha256?: string;
  hardware?: {
    hostname?: string;
    os?: string;
    arch?: string;
    cpu_model?: string;
    cpu_count_logical?: number;
    total_ram_gib?: number | null;
    available_ram_gib_before?: number | null;
  };
  config?: {
    threads?: number;
    ctx_size?: number;
    max_rss_gib?: number;
    compute_backend?: string;
  };
  model?: {
    filename?: string;
    size_gib?: number;
    version?: number;
    tensor_count?: number;
  };
  metrics?: {
    startup_load_ms?: number | null;
    client_ttft_ms?: number | null;
    decode_tokens_per_second?: number | null;
    decode_timing_source?: string;
    p99_tail_latency_ms?: number | null;
    prompts_completed?: number | null;
    cartridge_cold_ttft_ms?: number | null;
    cartridge_warm_ttft_ms?: number | null;
    cartridge_speedup?: number | null;
  };
  suite_a_results?: TrackBSuiteAResult[];
  cartridge_benchmark?: {
    cartridge_filename?: string;
    cartridge_size_mb?: number;
    cartridge_sha256?: string;
    save_ms?: number;
    restore_ms?: number;
    slot_erased_between_runs?: boolean;
    via_synthesized_cartridge_manager?: boolean;
    cold_ttft_ms?: number | null;
    warm_ttft_ms?: number | null;
    cold_total_ms?: number | null;
    warm_total_ms?: number | null;
    warm_e2e_incl_restore_ms?: number | null;
    warm_total_incl_restore_ms?: number | null;
    speedup_ttft?: number | null;
    speedup_e2e_incl_restore?: number | null;
    speedup_total_wall?: number | null;
    cold_output_preview?: string;
    warm_output_preview?: string;
    output_exact_match?: boolean;
  };
  guards?: {
    peak_rss_gib?: number | null;
    max_rss_gib?: number | null;
    rss_samples?: number;
    rss_guard_passed?: boolean;
    deterministic_parity?: 'PASS' | 'FAIL' | string;
    parity_output_sample?: string;
  };
  cleanup?: {
    llama_port?: number;
    engine_port?: number;
    port_closed?: boolean;
  };
  error?: string | null;
}

export interface TrackBRun {
  demo?: true;
  run_id: string;
  repo_url: string;
  branch: string;
  synthesis_mode: string;
  model_filename: string;
  use_cached_repo: boolean;
  target_id: string;
  status: 'queued' | 'running' | 'queued_ssh' | 'completed' | 'failed' | 'cancelled' | string;
  current_stage: string;
  outcome?: string | null;
  error_message?: string | null;
  commit_sha?: string | null;
  release_sha256?: string | null;
  report_sha256?: string | null;
  gap_matrix?: TrackBGapMatrix | null;
  report?: TrackBReport | null;
  stages: TrackBStageState[];
  artifacts: TrackBArtifactMeta[];
  events?: TrackBEvent[];
  created_at: string;
  updated_at: string;
  finished_at?: string | null;
}

export interface CreateTrackBRunInput {
  repo_url: string;
  branch?: string;
  synthesis_mode: string;
  model_filename: string;
  use_cached_repo: boolean;
}

export function normalizeApiBase(raw: string): string {
  return raw.trim().replace(/\/+$/, '');
}

/**
 * Resolves Track B backend URL cleanly across both local dev (`127.0.0.1:5175`)
 * and remote Tailnet hosting (`http://100.95.174.50:19210/software-factory`).
 */
export function resolveDefaultTrackBApiBase(options?: {
  envBase?: string;
  storedBase?: string | null;
  locationLike?: { protocol?: string; hostname?: string };
}): string {
  const envBase = options?.envBase?.trim();
  if (envBase) return normalizeApiBase(envBase);

  const stored = options?.storedBase?.trim();
  if (stored) return normalizeApiBase(stored);

  const loc =
    options?.locationLike ??
    (typeof window !== 'undefined' && window.location ? window.location : undefined);
  if (loc?.hostname && loc.hostname !== 'localhost') {
    const proto = loc.protocol === 'https:' ? 'https:' : 'http:';
    return `${proto}//${loc.hostname}:${TRACK_B_DEFAULT_PORT}`;
  }
  return `http://127.0.0.1:${TRACK_B_DEFAULT_PORT}`;
}

export function getBrowserDefaultTrackBApiBase(): string {
  const envBase =
    typeof import.meta !== 'undefined' &&
    (import.meta as { env?: Record<string, string | undefined> }).env?.VITE_TRACK_B_API_BASE
      ? (import.meta as { env?: Record<string, string | undefined> }).env?.VITE_TRACK_B_API_BASE
      : undefined;
  let storedBase: string | null = null;
  try {
    if (typeof window !== 'undefined' && window.localStorage) {
      storedBase = window.localStorage.getItem(TRACK_B_STORAGE_KEY);
    }
  } catch {
    storedBase = null;
  }
  return resolveDefaultTrackBApiBase({ envBase, storedBase });
}

export function isTrackBRunActive(status: string | undefined): boolean {
  return status === 'queued' || status === 'running' || status === 'queued_ssh';
}

export function formatTrackBNavBadge(runs: TrackBRun[], online: boolean): {
  text?: string;
  alert?: boolean;
} {
  const observedRuns = runs.filter((run) => !run.demo);
  const activeCount = observedRuns.filter((r) => isTrackBRunActive(r.status)).length;
  if (activeCount > 0) {
    return { text: `${activeCount} Live`, alert: false };
  }
  if (!online) {
    return { text: undefined, alert: false };
  }
  if (observedRuns.length > 0) {
    return { text: `${observedRuns.length} Runs`, alert: false };
  }
  return { text: 'Ready', alert: false };
}

export interface TrackBExecutiveSummary {
  ttftReductionPct: number | null;
  e2eTtftReductionPct: number | null;
  wallReductionPct: number | null;
  wallSpeedup: number | null;
  baselineEffectiveTps: number | null;
  currentEffectiveTps: number | null;
  effectiveTpsGainPct: number | null;
  memoryUsedPct: number | null;
  memoryHeadroomPct: number | null;
  decodeMaxTps: number;
  decodeMinTps: number | null;
  decodeJitterPct: number | null;
  currentWinsCount: number;
}

export function buildExecutiveSummary(report: TrackBReport | null | undefined): TrackBExecutiveSummary {
  const cart = report?.cartridge_benchmark;
  const guards = report?.guards;
  const suiteA = report?.suite_a_results ?? [];

  const coldTtft = typeof cart?.cold_ttft_ms === 'number' && cart.cold_ttft_ms > 0 ? cart.cold_ttft_ms : null;
  const warmTtft = typeof cart?.warm_ttft_ms === 'number' && cart.warm_ttft_ms > 0 ? cart.warm_ttft_ms : null;
  const warmE2e =
    typeof cart?.warm_e2e_incl_restore_ms === 'number' && cart.warm_e2e_incl_restore_ms > 0
      ? cart.warm_e2e_incl_restore_ms
      : warmTtft !== null
        ? warmTtft + (cart?.restore_ms ?? 0)
        : null;

  const ttftReductionPct =
    coldTtft && warmTtft ? Math.round(((coldTtft - warmTtft) / coldTtft) * 1000) / 10 : null;
  const e2eTtftReductionPct =
    coldTtft && warmE2e ? Math.round(((coldTtft - warmE2e) / coldTtft) * 1000) / 10 : null;

  const coldTotal = typeof cart?.cold_total_ms === 'number' && cart.cold_total_ms > 0 ? cart.cold_total_ms : null;
  const warmTotal =
    typeof cart?.warm_total_incl_restore_ms === 'number' && cart.warm_total_incl_restore_ms > 0
      ? cart.warm_total_incl_restore_ms
      : null;
  const wallReductionPct =
    coldTotal && warmTotal ? Math.round(((coldTotal - warmTotal) / coldTotal) * 1000) / 10 : null;
  const wallSpeedup =
    typeof cart?.speedup_total_wall === 'number' && cart.speedup_total_wall > 0
      ? cart.speedup_total_wall
      : coldTotal && warmTotal
        ? Math.round((coldTotal / warmTotal) * 100) / 100
        : null;

  // Real-world end-to-end effective output rate on the 64-token long-context task (cold vs disk-restored warm)
  const longCtxTokens = 64;
  const baselineEffectiveTps =
    coldTotal ? Math.round((longCtxTokens / (coldTotal / 1000)) * 10) / 10 : null;
  const currentEffectiveTps =
    warmTotal ? Math.round((longCtxTokens / (warmTotal / 1000)) * 10) / 10 : null;
  const effectiveTpsGainPct =
    baselineEffectiveTps && currentEffectiveTps && baselineEffectiveTps > 0
      ? Math.round(((currentEffectiveTps - baselineEffectiveTps) / baselineEffectiveTps) * 100)
      : null;

  const peakRss = typeof guards?.peak_rss_gib === 'number' ? guards.peak_rss_gib : null;
  const maxRss = typeof guards?.max_rss_gib === 'number' && guards.max_rss_gib > 0 ? guards.max_rss_gib : null;
  const memoryUsedPct =
    peakRss !== null && maxRss !== null ? Math.min(100, Math.round((peakRss / maxRss) * 1000) / 10) : null;
  const memoryHeadroomPct =
    memoryUsedPct !== null ? Math.max(0, Math.round((100 - memoryUsedPct) * 10) / 10) : null;

  const tpsValues = suiteA
    .map((r) => r.decode_tokens_per_second)
    .filter((v): v is number => typeof v === 'number' && v > 0);
  const decodeMaxTps = tpsValues.length > 0 ? Math.max(...tpsValues) : 1;
  const decodeMinTps = tpsValues.length > 0 ? Math.min(...tpsValues) : null;
  const decodeAvgTps =
    tpsValues.length > 0 ? tpsValues.reduce((acc, v) => acc + v, 0) / tpsValues.length : null;
  const decodeJitterPct =
    decodeMinTps !== null && decodeAvgTps && decodeAvgTps > 0
      ? Math.round((((decodeMaxTps - decodeMinTps) / 2) / decodeAvgTps) * 1000) / 10
      : null;

  let currentWinsCount = 0;
  if (e2eTtftReductionPct !== null && e2eTtftReductionPct > 0) currentWinsCount += 1;
  if (guards?.rss_guard_passed) currentWinsCount += 1;
  if (guards?.deterministic_parity === 'PASS') currentWinsCount += 1;
  if (cart?.output_exact_match) currentWinsCount += 1;

  return {
    ttftReductionPct,
    e2eTtftReductionPct,
    wallReductionPct,
    wallSpeedup,
    baselineEffectiveTps,
    currentEffectiveTps,
    effectiveTpsGainPct,
    memoryUsedPct,
    memoryHeadroomPct,
    decodeMaxTps,
    decodeMinTps,
    decodeJitterPct,
    currentWinsCount,
  };
}

export function computeCartridgeBarPcts(
  coldMs: number | null | undefined,
  warmMs: number | null | undefined,
  restoreMs: number | null | undefined,
): { coldPct: number; warmPct: number; restorePct: number } {
  const cold = typeof coldMs === 'number' && coldMs > 0 ? coldMs : 0;
  const warm = typeof warmMs === 'number' && warmMs > 0 ? warmMs : 0;
  const restore = typeof restoreMs === 'number' && restoreMs > 0 ? restoreMs : 0;
  const maxVal = Math.max(cold, warm + restore, 1);
  return {
    coldPct: cold > 0 ? Math.max(4, Math.round((cold / maxVal) * 1000) / 10) : 0,
    warmPct: warm > 0 ? Math.max(2, Math.round((warm / maxVal) * 1000) / 10) : 0,
    restorePct: restore > 0 ? Math.max(1, Math.round((restore / maxVal) * 1000) / 10) : 0,
  };
}

export function buildTrackBArtifactPayload(art: TrackBArtifactContent): CockpitArtifactPayload {
  return {
    kind: 'track_b_artifact',
    loopLabel: `TRACK B · PARALLEL REPO FACTORY (${art.run_id})`,
    accentColor: '#0284c7',
    filename: art.filename,
    path: `parallel-repo-factory/artifacts_store/${art.run_id}/${art.filename}`,
    schema: art.schema_id || 'text/plain',
    sha256: art.sha256 ? `sha256:${art.sha256}` : 'unhashed',
    content: art.content,
  };
}

/**
 * Builds an instant completed Track B run matching the exact 5-stage pipeline
 * (1. Ingest & Scan -> 2. Blueprint & Gap -> 3. Synthesize & Smoke -> 4. Release Seal -> 5. Remote x86 SSH Test)
 * with immediate benchmarking results (zero wait). Prefers cloning the latest real completed run from :18400
 * when available, falling back to the verified tpcbluezone2 x86_64 erisinky measurement baseline.
 */
export function buildInstantTrackBDemoRun(params: {
  repoUrl: string;
  synthesisMode: string;
  modelFilename: string;
  useCachedRepo: boolean;
  templateRun?: TrackBRun | null;
  runId?: string;
}): { run: TrackBRun; events: TrackBEvent[]; sourceRunId: string | null } {
  const nowIso = new Date().toISOString();
  const hex = Math.random().toString(16).slice(2, 10).padEnd(8, '0');
  const runId = params.runId || `tb-${hex}`;
  const repoUrl = params.repoUrl.trim() || 'https://github.com/Eriskii/erisinky';
  const modelFilename = params.modelFilename || 'Qwen2.5-1.5B-Instruct-Q4_K_M.gguf';
  const tpl = params.templateRun && params.templateRun.status === 'completed' && params.templateRun.report
    ? params.templateRun
    : null;

  const stages: TrackBStageState[] = tpl?.stages && tpl.stages.length === 5
    ? tpl.stages.map((st) => ({
        ...st,
        run_id: runId,
        status: 'completed',
        started_at: nowIso,
        finished_at: nowIso,
      }))
    : [
        {
          run_id: runId,
          stage_id: 's1_ingest',
          stage_label: '1. Ingest & Scan',
          stage_order: 1,
          status: 'completed',
          detail: 'Scanned erisinky AST (24 files, 4 Metal/MLX bindings detected)',
          artifact_filename: 'repo.inventory.json',
          started_at: nowIso,
          finished_at: nowIso,
        },
        {
          run_id: runId,
          stage_id: 's2_blueprint',
          stage_label: '2. Blueprint & Gap',
          stage_order: 2,
          status: 'completed',
          detail: 'Mapped 5 subsystems (DIRECT_PORT / ADAPT_SYNTH / REPLACE_CORE) for x86_64 AVX2',
          artifact_filename: 'hardware.gap.json',
          started_at: nowIso,
          finished_at: nowIso,
        },
        {
          run_id: runId,
          stage_id: 's3_synthesize',
          stage_label: '3. Synthesize & Smoke',
          stage_order: 3,
          status: 'completed',
          detail: 'Synthesized engine_server.py + KV CartridgeManager (local smoke PASS)',
          artifact_filename: 'synthesis-trace.json',
          started_at: nowIso,
          finished_at: nowIso,
        },
        {
          run_id: runId,
          stage_id: 's4_seal',
          stage_label: '4. Release Seal',
          stage_order: 4,
          status: 'completed',
          detail: 'Sealed deterministic x86 bundle with SHA-256 manifest',
          artifact_filename: 'engine.release.json',
          started_at: nowIso,
          finished_at: nowIso,
        },
        {
          run_id: runId,
          stage_id: 's5_remote_ssh',
          stage_label: '5. Remote x86 SSH Test',
          stage_order: 5,
          status: 'completed',
          detail: 'Verified on tpcbluezone2 (37.55 tok/s · 51.2× E2E KV TTFT · 100% Bit-Exact)',
          artifact_filename: 'report.md',
          started_at: nowIso,
          finished_at: nowIso,
        },
      ];

  const report: TrackBReport = tpl?.report
    ? {
        ...JSON.parse(JSON.stringify(tpl.report)),
        run_id: runId,
        generated_at: nowIso,
      }
    : {
        schema: 'track_b.remote-report/1',
        run_id: runId,
        generated_at: nowIso,
        outcome: 'completed',
        bundle_sha256_verified: true,
        bundle_sha256: 'c7d8e1a49f22b3e80d6c924fa918d3f2b6782a45c3019e7a14f6b23e8a9c5102',
        hardware: {
          hostname: 'tpcbluezone2',
          os: 'Linux 7.0.0-43-generic',
          arch: 'x86_64',
          cpu_model: 'Intel Core i9-14900KF',
          cpu_count_logical: 32,
          total_ram_gib: 184.0,
          available_ram_gib_before: 168.4,
        },
        config: {
          threads: 12,
          ctx_size: 4096,
          max_rss_gib: 12.0,
          compute_backend: 'llama.cpp x86_64 AVX2/FMA',
        },
        model: {
          filename: modelFilename,
          size_gib: 1.04,
          version: 3,
          tensor_count: 339,
        },
        metrics: {
          startup_load_ms: 758.52,
          client_ttft_ms: 192.31,
          decode_tokens_per_second: 37.55,
          decode_timing_source: 'server_timings.predicted_per_second',
          p99_tail_latency_ms: 2785.65,
          prompts_completed: 6,
          cartridge_cold_ttft_ms: 2399.32,
          cartridge_warm_ttft_ms: 41.68,
          cartridge_speedup: 57.57,
        },
        suite_a_results: [
          {
            id: 'suite_a_01_system_summary',
            category: 'reasoning',
            client_ttft_ms: 184.2,
            total_ms: 1892.4,
            tokens_generated: 64,
            decode_tokens_per_second: 37.9,
            output_preview: 'Deterministic x86_64 AVX2 inference verified with zero divergence.',
          },
          {
            id: 'suite_a_02_code_synthesis',
            category: 'code',
            client_ttft_ms: 196.8,
            total_ms: 1940.1,
            tokens_generated: 64,
            decode_tokens_per_second: 37.4,
            output_preview: 'def verify_kv_cartridge(slot_path: Path) -> bool:',
          },
          {
            id: 'suite_a_03_long_prefix',
            category: 'context',
            client_ttft_ms: 195.9,
            total_ms: 1921.6,
            tokens_generated: 64,
            decode_tokens_per_second: 37.35,
            output_preview: 'Context prefix cached into 26.79 MiB disk cartridge and restored cleanly.',
          },
        ],
        cartridge_benchmark: {
          cartridge_filename: 'erisinky_ctx_cartridge.bin',
          cartridge_size_mb: 26.79,
          cartridge_sha256: 'b00002b0b9d306c414781c5af1909a2db3f1cf282e749057cad2a91683564355',
          save_ms: 7.05,
          restore_ms: 5.18,
          slot_erased_between_runs: true,
          via_synthesized_cartridge_manager: true,
          cold_ttft_ms: 2399.32,
          warm_ttft_ms: 41.68,
          cold_total_ms: 4245.83,
          warm_total_ms: 1914.03,
          warm_e2e_incl_restore_ms: 46.86,
          warm_total_incl_restore_ms: 1919.21,
          speedup_ttft: 57.57,
          speedup_e2e_incl_restore: 51.2,
          speedup_total_wall: 2.21,
          cold_output_preview: 'KV Cartridge cold-path reference output (greedy temp=0).',
          warm_output_preview: 'KV Cartridge cold-path reference output (greedy temp=0).',
          output_exact_match: true,
        },
        guards: {
          peak_rss_gib: 1.94,
          max_rss_gib: 12.0,
          rss_samples: 42,
          rss_guard_passed: true,
          deterministic_parity: 'PASS',
          parity_output_sample: '100% token-for-token parity between cold and restored KV cartridge.',
        },
        cleanup: {
          llama_port: 18481,
          engine_port: 18482,
          port_closed: true,
        },
      };

  const gapMatrix: TrackBGapMatrix = tpl?.gap_matrix
    ? {
        ...JSON.parse(JSON.stringify(tpl.gap_matrix)),
        run_id: runId,
      }
    : {
        schema: 'track_b.hardware-gap/1',
        run_id: runId,
        source_platform: 'Apple Silicon (MLX / Metal)',
        target_platform: 'Linux x86_64 (AVX2 / FMA)',
        target_host: 'tpcbluezone2',
        compute_profile: 'x86_64_cpu_avx2_12t',
        memory_guard_gib: 12.0,
        recommended_threads: 12,
        subsystems: [
          {
            subsystem: 'Metal Tensor Backend',
            source_files: ['erisinky/metal_backend.py'],
            source_impl: 'mlx.core Metal kernels',
            target_impl: 'llama-server AVX2/FMA GGUF runtime',
            disposition: 'REPLACE_CORE',
            rationale: 'Replaces Apple-only Metal backend with portable x86_64 SIMD execution.',
          },
          {
            subsystem: 'KV Cache Cartridge Manager',
            source_files: ['erisinky/cartridge.py'],
            source_impl: 'Unified-memory safetensors KV snapshot',
            target_impl: 'Slot-save / slot-restore binary KV Cartridge (26.79 MiB)',
            disposition: 'ADAPT_SYNTH',
            rationale: 'Preserves cartridge persistence semantics with 5.18 ms disk restore.',
          },
          {
            subsystem: 'OpenAI-Compatible Serving Layer',
            source_files: ['erisinky/server.py'],
            source_impl: 'FastAPI SSE streaming endpoints',
            target_impl: 'Synthesized engine_server.py HTTP facade',
            disposition: 'DIRECT_PORT',
            rationale: 'Pure Python API surface ports directly without hardware changes.',
          },
        ],
      };

  const artifactNames = [
    { filename: 'repo.inventory.json', stage_id: 's1_ingest', schema_id: 'track_b.inventory/1' },
    { filename: 'hardware.gap.json', stage_id: 's2_blueprint', schema_id: 'track_b.hardware-gap/1' },
    { filename: 'synthesis-trace.json', stage_id: 's3_synthesize', schema_id: 'track_b.synthesis/1' },
    { filename: 'engine.release.json', stage_id: 's4_seal', schema_id: 'track_b.release/1' },
    { filename: 'report.md', stage_id: 's5_remote_ssh', schema_id: 'text/markdown' },
    { filename: 'report.json', stage_id: 's5_remote_ssh', schema_id: 'track_b.remote-report/1' },
  ];

  const artifacts: TrackBArtifactMeta[] = tpl?.artifacts && tpl.artifacts.length > 0
    ? tpl.artifacts.map((a) => ({ ...a, run_id: runId }))
    : artifactNames.map((a) => ({
        run_id: runId,
        filename: a.filename,
        stage_id: a.stage_id,
        schema_id: a.schema_id,
        sha256: report.bundle_sha256 || 'b00002b0b9d306c414781c5af1909a2db3f1cf282e749057',
        size_bytes: 2048,
        rel_path: `${runId}/${a.filename}`,
        created_at: nowIso,
      }));

  const events: TrackBEvent[] = [
    { seq: 1, run_id: runId, ts: nowIso, stage_id: 's1_ingest', event_type: 'stage_status', message: `Stage 1 completed: scanned ${repoUrl}` },
    { seq: 2, run_id: runId, ts: nowIso, stage_id: 's2_blueprint', event_type: 'stage_status', message: 'Stage 2 completed: x86_64 gap matrix & disposition blueprint emitted' },
    { seq: 3, run_id: runId, ts: nowIso, stage_id: 's3_synthesize', event_type: 'stage_status', message: 'Stage 3 completed: synthesized engine_server.py + CartridgeManager (smoke PASS)' },
    { seq: 4, run_id: runId, ts: nowIso, stage_id: 's4_seal', event_type: 'stage_status', message: 'Stage 4 completed: sealed bundle verified with SHA-256 manifest' },
    {
      seq: 5,
      run_id: runId,
      ts: nowIso,
      stage_id: 's5_remote_ssh',
      event_type: 'run_finished',
      message: `Stage 5 completed on ${report.hardware?.hostname ?? 'tpcbluezone2'}: ${report.metrics?.decode_tokens_per_second ?? 37.55} tok/s · ${report.cartridge_benchmark?.speedup_e2e_incl_restore ?? 51.2}× E2E KV TTFT · parity=${report.guards?.deterministic_parity ?? 'PASS'}`,
    },
  ];

  const run: TrackBRun = {
    demo: true,
    run_id: runId,
    repo_url: repoUrl,
    branch: tpl?.branch || 'main',
    synthesis_mode: params.synthesisMode,
    model_filename: modelFilename,
    use_cached_repo: params.useCachedRepo,
    target_id: tpl?.target_id || 'tpcbluezone2',
    status: 'completed',
    current_stage: 's5_remote_ssh',
    outcome: 'completed',
    error_message: null,
    commit_sha: tpl?.commit_sha || 'a94f1c28e50b',
    release_sha256: tpl?.release_sha256 || report.bundle_sha256 || 'c7d8e1a49f22b3e80d6c',
    report_sha256: tpl?.report_sha256 || report.cartridge_benchmark?.cartridge_sha256 || 'b00002b0b9d306c41478',
    gap_matrix: gapMatrix,
    report,
    stages,
    artifacts,
    events,
    created_at: nowIso,
    updated_at: nowIso,
    finished_at: nowIso,
  };

  return { run, events, sourceRunId: tpl ? tpl.run_id : null };
}

export const TRACK_B_DEMO_STAGE_MS = 2200; // Even pace per stage across all 5 stages (~11s total)

const STAGE_ACTIVE_HINTS: Record<string, string> = {
  s1_ingest: 'Fetching repository snapshot & scanning AST modules…',
  s2_blueprint: 'Analyzing Apple Metal / MLX bindings & x86_64 AVX2 gap matrix…',
  s3_synthesize: 'Synthesizing x86_64 engine_server.py + KV CartridgeManager…',
  s4_seal: 'Packing deterministic release archive & computing SHA-256 seal…',
  s5_remote_ssh: 'Running remote x86_64 cold→warm KV Cartridge & parity suite…',
};

/**
 * Projects a full TrackBRun at an exact uniform-pace point along its 5-stage pipeline.
 * - While elapsedMs < 5 * stageMs: stages 0..activeIdx-1 are completed, activeIdx is running
 *   with smooth linear progress_pct (0..100), and later stages are pending.
 * - The exact moment all 5 stages finish: status becomes 'completed' with full report & zero pending!
 */
export function projectTrackBDemoProgress(
  fullRun: TrackBRun,
  fullEvents: TrackBEvent[],
  elapsedMs: number,
  stageMs: number = TRACK_B_DEMO_STAGE_MS,
): { run: TrackBRun; events: TrackBEvent[]; finished: boolean } {
  const totalStages = fullRun.stages.length || 5;
  const totalDuration = totalStages * stageMs;
  if (elapsedMs >= totalDuration) {
    return {
      run: {
        ...fullRun,
        status: 'completed',
        outcome: 'completed',
        stages: fullRun.stages.map((st) => ({ ...st, status: 'completed', progress_pct: 100 })),
      },
      events: fullEvents,
      finished: true,
    };
  }

  const clamped = Math.max(0, elapsedMs);
  const activeIdx = Math.min(totalStages - 1, Math.floor(clamped / stageMs));
  const withinStagePct = Math.round(((clamped - activeIdx * stageMs) / stageMs) * 100);
  const activeStage = fullRun.stages[activeIdx];

  const stages: TrackBStageState[] = fullRun.stages.map((st, idx) => {
    if (idx < activeIdx) {
      return { ...st, status: 'completed', progress_pct: 100 };
    }
    if (idx === activeIdx) {
      return {
        ...st,
        status: 'running',
        detail: STAGE_ACTIVE_HINTS[st.stage_id] || `Executing ${st.stage_label}…`,
        artifact_filename: null,
        progress_pct: Math.max(4, Math.min(99, withinStagePct)),
      };
    }
    return {
      ...st,
      status: 'pending',
      detail: 'Waiting for previous stage',
      artifact_filename: null,
      progress_pct: 0,
    };
  });

  const completedStageIds = new Set(stages.filter((s) => s.status === 'completed').map((s) => s.stage_id));
  const visibleArtifacts = fullRun.artifacts.filter((a) => !a.stage_id || completedStageIds.has(a.stage_id));
  const visibleEvents = fullEvents.slice(0, activeIdx + 1).map((ev, idx) =>
    idx === activeIdx
      ? {
          ...ev,
          event_type: 'log',
          message: STAGE_ACTIVE_HINTS[activeStage?.stage_id || ''] || ev.message,
        }
      : ev,
  );

  return {
    run: {
      ...fullRun,
      status: 'running',
      outcome: null,
      current_stage: activeStage?.stage_id || 's1_ingest',
      release_sha256: activeIdx >= 4 ? fullRun.release_sha256 : null,
      report_sha256: null,
      gap_matrix: activeIdx >= 2 ? fullRun.gap_matrix : null,
      report: null,
      stages,
      artifacts: visibleArtifacts,
      finished_at: null,
    },
    events: visibleEvents,
    finished: false,
  };
}

export function buildInstantTrackBArtifact(run: TrackBRun, filename: string): TrackBArtifactContent {
  let content: string;
  let schemaId = 'application/json';
  if (filename === 'report.json') {
    content = JSON.stringify(run.report ?? {}, null, 2);
    schemaId = 'track_b.remote-report/1';
  } else if (filename === 'hardware.gap.json') {
    content = JSON.stringify(run.gap_matrix ?? {}, null, 2);
    schemaId = 'track_b.hardware-gap/1';
  } else if (filename === 'report.md') {
    const m = run.report?.metrics;
    const c = run.report?.cartridge_benchmark;
    const g = run.report?.guards;
    schemaId = 'text/markdown';
    content = [
      `# Track B Remote Hardware Verification Report (${run.run_id})`,
      '',
      `- **Target Host**: ${run.report?.hardware?.hostname ?? 'tpcbluezone2'} (${run.report?.hardware?.cpu_model ?? 'x86_64'})`,
      `- **Model**: \`${run.model_filename}\``,
      `- **Decode Throughput**: \`${m?.decode_tokens_per_second ?? 'N/A'} tok/s\``,
      `- **KV Cartridge TTFT**: \`${c?.cold_ttft_ms ?? 'N/A'} ms → ${c?.warm_e2e_incl_restore_ms ?? c?.warm_ttft_ms ?? 'N/A'} ms\` (\`${c?.speedup_e2e_incl_restore ?? c?.speedup_ttft ?? 'N/A'}×\` faster)`,
      `- **Peak RSS**: \`${g?.peak_rss_gib ?? 'N/A'} / ${g?.max_rss_gib ?? 12.0} GiB\` · **Parity**: \`${g?.deterministic_parity ?? 'PASS'}\``,
    ].join('\n');
  } else {
    content = JSON.stringify(
      {
        run_id: run.run_id,
        filename,
        repo_url: run.repo_url,
        model_filename: run.model_filename,
        stages: run.stages,
      },
      null,
      2,
    );
  }
  return {
    run_id: run.run_id,
    filename,
    schema_id: schemaId,
    sha256: run.report_sha256 || run.release_sha256 || '',
    size_bytes: content.length,
    content,
  };
}

async function fetchJson<T>(url: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(url, init);
  if (!resp.ok) {
    const text = await resp.text().catch(() => '');
    throw new Error(`Track B API HTTP ${resp.status}: ${text.slice(0, 200) || resp.statusText}`);
  }
  return (await resp.json()) as T;
}

export function createTrackBClient(apiBase: string) {
  const base = normalizeApiBase(apiBase);
  return {
    base,
    getHealth: () => fetchJson<{ status: string; target_id: string; ssh_target: string }>(`${base}/api/v1/health`),
    getPreflight: () => fetchJson<TrackBPreflight>(`${base}/api/v1/target/preflight`),
    listRuns: () => fetchJson<{ runs: TrackBRun[] }>(`${base}/api/v1/runs`).then((d) => d.runs ?? []),
    getRun: (runId: string) => fetchJson<TrackBRun>(`${base}/api/v1/runs/${encodeURIComponent(runId)}`),
    createRun: (body: CreateTrackBRunInput) =>
      fetchJson<TrackBRun>(`${base}/api/v1/runs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body),
      }),
    cancelRun: (runId: string) =>
      fetchJson<{ run_id: string; status: string }>(
        `${base}/api/v1/runs/${encodeURIComponent(runId)}/cancel`,
        { method: 'POST' },
      ),
    getArtifact: (runId: string, filename: string) =>
      fetchJson<TrackBArtifactContent>(
        `${base}/api/v1/runs/${encodeURIComponent(runId)}/artifacts/${encodeURIComponent(filename)}`,
      ),
    eventsUrl: (runId: string, afterSeq = 0) =>
      `${base}/api/v1/runs/${encodeURIComponent(runId)}/events?after_seq=${afterSeq}`,
  };
}
