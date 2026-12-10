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
    ['running', 'queued', 'queued_ssh'].includes(String(r.status || '').toLowerCase()),
  );

  const completedWithMetrics = runs
    .filter((r) => {
      const dec = r.report?.metrics?.decode_tokens_per_second;
      return r.status === 'completed' && typeof dec === 'number' && Number.isFinite(dec) && dec > 0;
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
  const activeCount = runs.filter((r) => isTrackBRunActive(r.status)).length;
  if (activeCount > 0) {
    return { text: `${activeCount} Live`, alert: false };
  }
  if (!online) {
    return { text: undefined, alert: false };
  }
  if (runs.length > 0) {
    return { text: `${runs.length} Runs`, alert: false };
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
