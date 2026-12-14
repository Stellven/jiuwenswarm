/**
 * Typed client for the unified 3-Loop Software Factory Cockpit BFF (/api/factory/cockpit/*).
 */
import { getApiBase } from '../../../utils/env';

export type CapabilityStatus =
  | 'live'
  | 'degraded_file_fallback'
  | 'degraded_offline'
  | 'cli_only'
  | 'planned_slot'
  | 'ready_for_pr';

export type BenchmarkDimensionKey = 'decode' | 'ttft' | 'mem' | 'quality' | 'p99';

export interface BenchmarkProvenance {
  kind: 'live_measured' | 'historical_measured' | 'modeled' | 'unavailable';
  receipt?: string;
  row?: number | null;
  recorded_at?: string | null;
  timing_source?: string;
  boundary?: string;
  unit?: string;
  statistic?: string;
  aggregation?: string;
  workload?: string;
  request?: string;
  report_pointer?: string;
  report_sha256?: string;
  reason?: string;
}

export interface BenchmarkDimensionCeiling {
  label: string;
  unit: string;
  ceiling: number;
  higher_better: boolean;
}

export interface BenchmarkDimensionScore {
  pct: number | null;
  raw_value: number | string | boolean | null;
  raw_display: string;
  delta: string | null;
  measured: boolean;
  guard_failed: boolean;
  provenance?: BenchmarkProvenance;
}

export interface LiveBenchmarkPoint {
  kernel_profile?: KernelProfileSummary;
  cycle: number;
  generation_label: string;
  tag: string;
  delivery_id: string | null;
  task_id: string | null;
  run_id: string | null;
  plan_id: string | null;
  intent_run_id: string | null;
  release_digest: string | null;
  lab_request_id: string | null;
  report_sha256: string | null;
  timestamp: number | null;
  timestamp_iso: string | null;
  composite_pct: number | null;
  headroom_pct: number | null;
  delta_pct: number | null;
  direction: 'up' | 'down' | 'flat';
  guard_passed: boolean;
  measured: boolean;
  status: 'baseline' | 'live_peak' | 'certified' | 'regression_dip' | 'guard_blocked' | 'running';
  dimensions: Record<BenchmarkDimensionKey, BenchmarkDimensionScore>;
  driver: { loop: 'factory' | 'lab' | 'rsi'; label: string };
  rsi_driver: { diagnosis_key: string; summary: string } | null;
}

export interface LiveBenchmarkScorecard {
  cycle: number | null;
  generation_label: string | null;
  composite_pct: number | null;
  headroom_pct: number | null;
  delta_pct: number | null;
  measured_dimension_count: number;
  dimensions: Record<BenchmarkDimensionKey, BenchmarkDimensionScore>;
}

export interface LiveBenchmarkPayload {
  schema: string;
  source: string;
  roofline: {
    score_pct: number;
    label: string;
    hardware_profile: string;
    hardware_label: string;
    dimension_ceilings: Record<BenchmarkDimensionKey, BenchmarkDimensionCeiling>;
  };
  latest_scorecard: LiveBenchmarkScorecard;
  series: LiveBenchmarkPoint[];
  measured_count: number;
  in_flight_count: number;
}

export interface IeWindowStats {
  hours: number;
  delivered_count: number;
  reported_count: number;
  valid_count: number;
  winning_count: number;
  ie_per_hour: number;
  valid_ie_per_hour: number;
}

export interface CockpitDelivery {
  delivery_id: string;
  node_id: string;
  candidate_id: string | null;
  task_id: string | null;
  run_id: string | null;
  plan_id: string | null;
  intent_run_id: string | null;
  delivered_at: number | null;
  delivered_at_iso: string | null;
  release_digest: string | null;
  lab_request_id: string | null;
  lab_state: string | null;
  report_sha256: string | null;
  verdict: string | null;
  valid: boolean | null;
  metrics: Record<string, unknown>;
  winner: boolean;
}

export interface CockpitConnection {
  id: string;
  kind: 'solid' | 'dashed';
  from_loop: 'factory' | 'lab' | 'rsi';
  to_loop: 'factory' | 'lab' | 'rsi';
  label: string;
  status: CapabilityStatus;
  count: number;
  slot_id?: string;
}

export interface CockpitSlot {
  id: string;
  title: string;
  loop: string;
  direction: string;
  status: CapabilityStatus;
  contract_schema: string;
  description: string;
  prerequisites: string[];
  implemented: boolean;
}

export interface LabGatewayCapabilities {
  health: boolean;
  requests: boolean;
  queue: boolean;
  targets: boolean;
  measurements: boolean;
  runs: boolean;
  retries: boolean;
}

export interface LabTargetSummary {
  target_id: string;
  team_id?: string | null;
  profile?: string | null;
  hardware?: string | null;
  enabled: boolean;
  reachable: boolean;
  ready: boolean;
  advertised: boolean;
  issues: string[];
}

export interface LabMeasurementIndexSummary {
  available: boolean;
  measured_row_count: number;
}

export interface BackendSeamDescriptor {
  id: string;
  loop: 'factory' | 'lab' | 'rsi';
  title: string;
  endpoint: string;
  status: CapabilityStatus;
  wired: boolean;
  note: string;
}

export interface LabRequestSummary {
  request_id: string;
  task_id?: string | null;
  run_id?: string | null;
  node_id?: string | null;
  candidate_id?: string | null;
  source_plan_id?: string | null;
  source_intent_id?: string | null;
  package_id?: string | null;
  release_digest?: string | null;
  state: string;
  outcome?: string | null;
  report_valid?: boolean | null;
  checks_summary?: string | null;
  message_count?: number;
  open_questions?: number;
  invalid_count?: number;
  ignored_count?: number;
  accepted_by?: string | null;
  target_id?: string | null;
  hardware?: string | null;
  accepted_profile?: string | null;
  admission_ok?: boolean | null;
  manager_verified?: boolean | null;
  diagnosis_count?: number;
  diagnosis_ids?: string[];
  latest_diagnosis_question?: string | null;
  verdict?: string | null;
  valid?: boolean | null;
  report_sha256?: string | null;
  metrics?: Record<string, unknown>;
  updated_at?: number | null;
  updated_at_iso?: string | null;
  source?: string;
  custody_available?: boolean;
}

export interface LabRequestMessage {
  id?: string;
  sender?: string;
  seq?: number;
  type?: string;
  at?: string;
  timestamp?: string | number;
  created?: string | number;
  body?: Record<string, unknown> | null;
}

export interface LabRequestDetail extends LabRequestSummary {
  status: CapabilityStatus;
  admission?: Record<string, unknown> | null;
  package?: {
    package_id?: string | null;
    origin?: Record<string, unknown> | null;
    release_digest?: string | null;
    contract?: { id?: string | null; sha256?: string | null } | null;
    lab_task?: Record<string, unknown> | null;
  } | null;
  messages: LabRequestMessage[];
  invalid_messages: unknown[];
  diagnoses: Array<Record<string, unknown>>;
  report?: Record<string, unknown> | null;
  report_markdown?: string | null;
}

export interface CustodyExportResult {
  export_id: string;
  request_id: string;
  task_id: string;
  valid: boolean | null;
  state: string | null;
  report_sha256: string | null;
  archive_sha256: string;
  archive_bytes: number;
  files: string[];
  download_url: string;
}

export interface RsiRunEvidenceResponse {
  status: CapabilityStatus;
  source: string;
  run_id: string;
  evidence: Record<string, unknown>;
}

export interface SlotInvokeResponse {
  schema: string;
  slot_id: string;
  implemented: boolean;
  status: CapabilityStatus;
  contract_schema: string;
  prerequisites?: string[];
  message?: string;
  result?: Record<string, unknown>;
}

export interface CockpitLineageTimelineEvent {
  loop: 'factory' | 'lab' | 'rsi';
  stage: string;
  event: string;
  ref_id?: string | null;
  timestamp?: number | null;
}

export interface CockpitLineage {
  schema: string;
  lineage_id: string;
  intent_run_id: string | null;
  plan_id: string | null;
  scheduler_run_id: string | null;
  task_id: string | null;
  intent: Record<string, unknown> | null;
  plan: Record<string, unknown> | null;
  scheduler_run: Record<string, unknown> | null;
  deliveries: CockpitDelivery[];
  lab_requests: Record<string, unknown>[];
  rsi_handoffs: Record<string, unknown>[];
  diagnoses: Record<string, unknown>[];
  future_links: {
    child_intent_ids: string[];
    admitted_cc_versions: string[];
  };
  timeline: CockpitLineageTimelineEvent[];
  anchors: string[];
}

export interface KernelProfileSummary {
  status: string;
  counters: string;
  context: { candidate_id: string; target_profile: string; gpu_uuid: string; parent_sha256: string };
  measured_ai_ratio: number | null;
  achieved_bw_gb_s: number | null;
  launches_per_tok: number | null;
  top_kernels: Array<{ name: string; pct_of_decode: number }>;
}

export interface CdrWaveCandidate {
  kernel_profile?: KernelProfileSummary;
  id: string;
  gpu?: number | string | null;
  quant: string;
  control: boolean;
  evaluated: boolean;
  decode_tok_s: number | null;
  ttft_ms: number | null;
  vram_peak_mib: number | null;
  speedup_x: number | null;
  ci95: [number, number] | null;
  comparison_baseline: string | null;
  comparison_text: string;
  parity: boolean | null;
  stage1: boolean | null;
  eligible: boolean;
  is_pareto: boolean;
  stack: { C: string; D: string; R: string };
  source: string;
  benchmark_provenance?: BenchmarkProvenance;
  ttft_provenance?: BenchmarkProvenance;
  stock_comparison?: { candidate_id: string; gpu: string | number; decode_tok_s: number; row: number } | null;
}

export interface CdrWavePrunedDecision {
  kind: string;
  candidate_id: string;
  reason: string;
}

export interface CdrWaveCcAction {
  cc: string;
  version: string;
  role: string;
  action: 'create' | 'replace' | 'upgrade' | string;
  detail?: string;
}

export interface CdrWaveArtifactRef {
  name: string;
  kind: 'ir' | 'html' | 'md' | string;
  label: string;
  scope?: 'wave' | 'campaign' | string;
}

export interface CdrWaveSummary {
  wave_id: string;
  label: string;
  campaign_group?: string | null;
  objective: string;
  dimension_shape: string;
  target_profile: string;
  model: string;
  parent_winner: string | null;
  disjoint: boolean | null;
  tlc_passed: boolean | null;
  updated_at: number | null;
  updated_at_iso: string | null;
  files: string[];
  stock_baseline_decode: number | null;
  stock_baseline_vram_mib?: number | null;
  best_candidate_id: string | null;
  best_quant: string | null;
  best_decode_tok_s: number | null;
  best_speedup_x: number | null;
  best_vram_mib: number | null;
  delta_decode_tok_s?: number | null;
  delta_speedup_x?: number | null;
  pareto_vram_gain_mib?: number | null;
  planned_deliveries?: number;
  cumulative_deliveries?: number;
  evaluated_count: number;
  total_candidates: number;
  pruned_count: number;
  cc_actions?: CdrWaveCcAction[];
  ir_artifacts?: CdrWaveArtifactRef[];
  report_artifacts?: CdrWaveArtifactRef[];
  candidates: CdrWaveCandidate[];
  pruned_decisions: CdrWavePrunedDecision[];
}

export interface CdrWaveProgressionPoint {
  wave_id: string;
  label: string;
  campaign_group?: string | null;
  dimension_shape: string;
  parent_winner: string | null;
  target_profile: string;
  model: string;
  best_candidate_id: string;
  best_quant: string;
  best_decode_tok_s: number;
  best_speedup_x: number | null;
  delta_decode_tok_s?: number | null;
  delta_speedup_x?: number | null;
  pareto_vram_gain_mib?: number | null;
  stock_baseline_decode: number | null;
  best_vram_mib: number | null;
  planned_deliveries?: number;
  cumulative_deliveries?: number;
  evaluated_count: number;
  pruned_count: number;
  cc_actions?: CdrWaveCcAction[];
  ir_artifacts?: CdrWaveArtifactRef[];
  report_artifacts?: CdrWaveArtifactRef[];
  updated_at_iso: string | null;
}

export interface CdrWavesPayload {
  waves: CdrWaveSummary[];
  carryover_progression: CdrWaveProgressionPoint[];
  active_profile: {
    target_profile: string;
    model: string;
    source: string;
  } | null;
}

export interface ContinuousRunIteration {
  iteration: number;
  status: 'pending' | 'running' | 'completed' | 'skipped' | 'failed' | string;
  parent_winner: string | null;
  resolved_parent_winner: string | null;
  deliveries_budget: number;
  intent_id: string | null;
  best_candidate_id: string | null;
  best_decode_tok_s: number | null;
  started_at: number | null;
  finished_at: number | null;
  note: string;
}

export interface ContinuousRunCampaign {
  schema: string;
  campaign_id: string;
  prompt: string;
  target_profile: string;
  dimension_shape: string | { C: number; D: number; R: number };
  iterations_k: number;
  deliveries_per_run: number;
  total_deliveries_budget: number;
  carry_over_best: boolean;
  initial_parent_winner: string | null;
  status: 'running' | 'stopping_after_current' | 'stopped_gracefully' | 'completed' | 'failed' | string;
  phase?: string | null;
  observed?: boolean;
  current_iteration: number;
  completed_iterations: number;
  stop_after_current: boolean;
  created_at: number;
  created_at_iso: string | null;
  updated_at: number;
  updated_at_iso: string | null;
  iterations: ContinuousRunIteration[];
}

export interface ContinuousRunsPayload {
  active_campaign_id: string | null;
  campaigns: ContinuousRunCampaign[];
}

export interface KernelProfile {
  profiler_tier: 'tier3a_nsys' | 'tier3a_cuda_events' | 'tier3b_ncu';
  achieved_gbps: number | null;
  bottleneck_class: string;
  top_kernels: { name: string; op_type: string; pct_of_decode: number }[];
  recommended_cc_targets: { cc_id: string; slot: string }[];
  provenance?: { target_profile?: string; dram_source?: string };
  source?: string;
  recorded_at?: string;
}

export interface CockpitSnapshot {
  schema: string;
  generated_at: number;
  generated_at_iso: string | null;
  kpi: {
    ie_per_hour: {
      window_1h: IeWindowStats;
      window_24h: IeWindowStats;
      total: {
        delivered_count: number;
        reported_count: number;
        valid_count: number;
        winning_count: number;
      };
      multi_delivery_runs: number;
    };
    factory: {
      status: CapabilityStatus;
      active_intents: number;
      active_plans: number;
      active_schedulers: number;
      total_runs: number;
      delivery_count: number;
      sealed_release_count: number;
      tlc_pass_rate: number | null;
    };
    lab: {
      status: CapabilityStatus;
      queue_depth: number;
      running_count: number;
      reported_valid_count: number;
      online_devices: number;
      diagnosis_requests: number;
    };
    rsi: {
      status: CapabilityStatus;
      autonomy_level: string;
      mode: string;
      pending_approvals: number;
      codex_tokens_remaining: number | null;
      diagnosis_count: number;
    };
  };
  live_benchmark: LiveBenchmarkPayload;
  loops: {
    factory: {
      status: CapabilityStatus;
      source: string;
      degraded_reason: string | null;
      summary: Record<string, unknown>;
      intents: Record<string, unknown>[];
      plans: Record<string, unknown>[];
      scheduler_runs: Record<string, unknown>[];
    };
    lab: {
      status: CapabilityStatus;
      source: string;
      degraded_reason: string | null;
      summary: Record<string, unknown>;
      health?: Record<string, unknown>;
      gateway_capabilities?: LabGatewayCapabilities;
      targets?: LabTargetSummary[];
      queue?: {
        deliveries?: Array<Record<string, unknown>>;
        unavailable_targets?: string[];
      };
      measurement_index?: LabMeasurementIndexSummary;
      requests: LabRequestSummary[];
    };
    rsi: {
      status: CapabilityStatus;
      source: string;
      degraded_reason: string | null;
      operator_configured: boolean;
      summary: Record<string, unknown>;
      report_handoffs: Record<string, unknown>[];
      diagnoses: Record<string, unknown>[];
      raw_status?: Record<string, unknown> | null;
    };
  };
  connections: CockpitConnection[];
  backend_seams?: BackendSeamDescriptor[];
  deliveries: CockpitDelivery[];
  lineages: CockpitLineage[];
  slots: CockpitSlot[];
  cdr_waves?: CdrWavesPayload;
  continuous_runs?: ContinuousRunsPayload;
  kernel_profile?: KernelProfile;
}

function apiUrl(path: string): string {
  const base = getApiBase();
  return `${base}${path}`;
}

function isRecord(value: unknown): value is Record<string, unknown> {
  return typeof value === 'object' && value !== null && !Array.isArray(value);
}

function hasRecords(value: unknown, keys: string[]): value is Record<string, Record<string, unknown>> {
  return isRecord(value) && keys.every((key) => isRecord(value[key]));
}

function recordList(value: unknown): value is Array<Record<string, unknown>> {
  return Array.isArray(value) && value.every(isRecord);
}

function isBenchmarkScorecard(value: unknown): boolean {
  if (!isRecord(value) || !isRecord(value.dimensions)) return false;
  const dimensions = value.dimensions;
  return ['decode', 'ttft', 'mem', 'quality', 'p99'].every((key) => {
    const dim = dimensions[key];
    return isRecord(dim) && typeof dim.measured === 'boolean' && typeof dim.raw_display === 'string';
  });
}

function validateSnapshot(value: unknown): CockpitSnapshot {
  if (!isRecord(value) || value.schema !== 'factory.cockpit-snapshot/1'
    || typeof value.generated_at !== 'number' || !Number.isFinite(value.generated_at)
    || !hasRecords(value.kpi, ['factory', 'lab', 'rsi', 'ie_per_hour'])
    || !hasRecords(value.kpi.ie_per_hour, ['window_1h', 'window_24h', 'total'])
    || !hasRecords(value.loops, ['factory', 'lab', 'rsi'])
    || !['deliveries', 'lineages', 'slots', 'connections'].every((key) => recordList(value[key]))
    || (value.backend_seams !== undefined && !recordList(value.backend_seams))
    || !isRecord(value.live_benchmark) || !recordList(value.live_benchmark.series)
    || !isRecord(value.live_benchmark.roofline)
    || !value.live_benchmark.series.every(isBenchmarkScorecard)
    || !isBenchmarkScorecard(value.live_benchmark.latest_scorecard)
    || (value.cdr_waves !== undefined && (!isRecord(value.cdr_waves) || !recordList(value.cdr_waves.waves)
      || !value.cdr_waves.waves.every((wave) => typeof wave.wave_id === 'string' && Array.isArray(wave.files)
        && typeof wave.target_profile === 'string' && typeof wave.model === 'string' && recordList(wave.candidates)
        && wave.candidates.every((row) => typeof row.id === 'string' && typeof row.quant === 'string'
          && isRecord(row.stack)
          && ['decode_tok_s', 'ttft_ms', 'vram_peak_mib', 'speedup_x'].every((key) =>
            row[key] === null || (typeof row[key] === 'number' && Number.isFinite(row[key])))))))
    || (value.continuous_runs !== undefined && (!isRecord(value.continuous_runs)
      || !recordList(value.continuous_runs.campaigns)))
    || (value.kernel_profile !== undefined && (!isRecord(value.kernel_profile)
      || typeof value.kernel_profile.bottleneck_class !== 'string'
      || !recordList(value.kernel_profile.top_kernels) || !recordList(value.kernel_profile.recommended_cc_targets)))) {
    throw new Error('Invalid Cockpit telemetry snapshot');
  }
  return value as unknown as CockpitSnapshot;
}

async function fetchJson<T>(path: string, init?: RequestInit): Promise<T> {
  const resp = await fetch(apiUrl(path), {
    ...init,
    headers: {
      Accept: 'application/json',
      ...(init?.headers ?? {}),
    },
  });
  if (!resp.ok) {
    let detail = `HTTP ${resp.status}`;
    try {
      const errBody = (await resp.json()) as { detail?: string; error?: string };
      detail = errBody.detail || errBody.error || detail;
    } catch {
      // ignore non-JSON error body
    }
    throw new Error(detail);
  }
  return (await resp.json()) as T;
}

export interface CcCatalogRoi {
  dispatches: number;
  build_pass_rate: number | null;
  parity_pass_rate: number | null;
  median_tok_s_delta: number | null;
  best_speedup: number | null;
  last_win_wave: string | null;
  recommended_action: 'promote' | 'keep' | 'repair' | 'archive' | string;
}

export interface CcCatalogQualification {
  receipt_id: string | null;
  outcome: string;
  verdict: string;
  release_digest: string;
  recorded_at: string | null;
  parity_summary: {
    verdict?: string;
    training_passed?: number;
    training_total?: number;
    held_out_passed?: number;
    held_out_total?: number;
    fault_controls_passed?: number;
    fault_controls_total?: number;
  } | null;
  source_locator: string | null;
}

export interface CcRsiRepairLink {
  kind: string;
  diagnosis_id: string;
  state: string;
  summary: string;
  target_cc: string;
  patch_receipt: string | null;
}

export interface CcCatalogEntry {
  id: string;
  dir_name: string;
  version: string;
  root_kind: 'ccs' | 'capability_capsules' | 'store_ccv2' | string;
  is_symlink_bridge: boolean;
  status: 'active' | 'archived' | 'under_repair' | 'experimental' | string;
  profile_bindings: string[];
  sealed_sha256: string;
  capabilities: string[];
  description: string;
  has_checker: boolean;
  has_method: boolean;
  has_run_py: boolean;
  roi: CcCatalogRoi;
  qualification: CcCatalogQualification;
  rsi_repair: CcRsiRepairLink | null;
}

export interface CcExternalRepoPreset {
  id: string;
  label: string;
  locator: string;
  license: string;
  file: string;
  cc_id: string;
  target: string;
  version: string;
  symbol: string;
  profile_bindings: string[];
  changes: string;
  preserves: string;
  operations: Record<string, string>;
  reference_programs: Record<string, unknown>;
  training: Array<Record<string, unknown>>;
  held_out: Array<Record<string, unknown>>;
}

export interface CcIngestPreviewPayload {
  schema: string;
  ok: boolean;
  receipt_id: string;
  job_id: string | null;
  task_id: string;
  outcome: string;
  cc_id: string;
  target: string;
  version: string;
  profile_bindings: string[];
  changes: string;
  operations: Record<string, string>;
  sealed_sha256: string;
  qualification_id: string | null;
  qualification_verdict: string | null;
  parity_summary: {
    verdict?: string;
    training_passed: number;
    training_total: number;
    held_out_passed: number;
    held_out_total: number;
    fault_controls_passed: number;
    fault_controls_total: number;
  };
  source_provenance: Record<string, unknown>;
  manifest: Record<string, unknown> | null;
  bundle_files: string[];
  reasons: string[];
  preview_only: boolean;
  recorded_at: string;
}

export interface CcFactoryCatalogPayload {
  schema: string;
  generated_at_iso: string;
  operator_enabled: boolean;
  summary: {
    total_count: number;
    active_count: number;
    archived_count: number;
    under_repair_count: number;
    experimental_count: number;
    qualified_receipt_count: number;
    rsi_repair_link_count: number;
  };
  entries: CcCatalogEntry[];
  receipts: CcIngestPreviewPayload[];
  presets: CcExternalRepoPreset[];
}

export const cockpitApi = {
  getSnapshot(signal?: AbortSignal): Promise<CockpitSnapshot> {
    return fetchJson<unknown>('/api/factory/cockpit/snapshot', { signal }).then(validateSnapshot);
  },

  getLineage(refId: string, signal?: AbortSignal): Promise<CockpitLineage> {
    return fetchJson<CockpitLineage>(`/api/factory/cockpit/lineage/${encodeURIComponent(refId)}`, { signal });
  },

  getSlots(signal?: AbortSignal): Promise<{ schema: string; slots: CockpitSlot[] }> {
    return fetchJson<{ schema: string; slots: CockpitSlot[] }>('/api/factory/cockpit/slots', { signal });
  },

  getLabRequests(signal?: AbortSignal): Promise<CockpitSnapshot['loops']['lab']> {
    return fetchJson<CockpitSnapshot['loops']['lab']>('/api/factory/cockpit/lab/requests', { signal });
  },

  getLabRequestDetail(reqId: string, signal?: AbortSignal): Promise<LabRequestDetail> {
    return fetchJson<LabRequestDetail>(`/api/factory/cockpit/lab/requests/${encodeURIComponent(reqId)}`, { signal });
  },

  exportLabCustody(reqId: string): Promise<CustodyExportResult> {
    return fetchJson<CustodyExportResult>(
      `/api/factory/cockpit/lab/requests/${encodeURIComponent(reqId)}/export-custody`,
      { method: 'POST' },
    );
  },

  custodyDownloadUrl(downloadUrl: string): string {
    if (downloadUrl.startsWith('http://') || downloadUrl.startsWith('https://')) {
      return downloadUrl;
    }
    return apiUrl(downloadUrl);
  },

  postRsiOrchestration(payload: Record<string, unknown>): Promise<Record<string, unknown>> {
    return fetchJson<Record<string, unknown>>('/api/factory/cockpit/rsi/orchestration', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    });
  },

  getRsiStatus(signal?: AbortSignal): Promise<CockpitSnapshot['loops']['rsi']> {
    return fetchJson<CockpitSnapshot['loops']['rsi']>('/api/factory/cockpit/rsi/status', { signal });
  },

  getRsiRunEvidence(runId: string, signal?: AbortSignal): Promise<RsiRunEvidenceResponse> {
    return fetchJson<RsiRunEvidenceResponse>(
      `/api/factory/cockpit/rsi/run-evidence/${encodeURIComponent(runId)}`,
      { signal },
    );
  },

  async invokeSlot(slotId: string, payload: Record<string, unknown> = {}): Promise<SlotInvokeResponse> {
    const resp = await fetch(apiUrl(`/api/factory/cockpit/slots/${encodeURIComponent(slotId)}/invoke`), {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
    });
    const body = (await resp.json().catch(() => ({}))) as SlotInvokeResponse & { detail?: string; error?: string };
    if (resp.ok || resp.status === 501) {
      return body;
    }
    throw new Error(body.detail || body.error || `HTTP ${resp.status}`);
  },

  getContinuousRuns(signal?: AbortSignal): Promise<ContinuousRunsPayload> {
    return fetchJson<ContinuousRunsPayload>('/api/factory/cockpit/continuous-runs', { signal });
  },

  async startContinuousRun(payload: {
    prompt: string;
    target_profile: string;
    iterations_k: number;
    deliveries_per_run: number;
    dimension_shape: string | { C: number; D: number; R: number };
    carry_over_best: boolean;
    initial_parent_winner?: string | null;
    profile_tier?: 'auto' | 'tier3a' | 'tier3b';
    finalists?: 1 | 3;
  }): Promise<{ ok: boolean; status: number; campaign?: ContinuousRunCampaign; detail?: string }> {
    const resp = await fetch(apiUrl('/api/factory/cockpit/continuous-runs'), {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
    });
    const body = (await resp.json().catch(() => ({}))) as ContinuousRunCampaign & { detail?: string; error?: string };
    if (resp.ok) {
      return { ok: true, status: resp.status, campaign: body };
    }
    return {
      ok: false,
      status: resp.status,
      detail: body.detail || body.error || `HTTP ${resp.status}`,
    };
  },

  async stopContinuousRunAfterCurrent(
    campaignId: string,
  ): Promise<{ ok: boolean; status: number; campaign?: ContinuousRunCampaign; detail?: string }> {
    const resp = await fetch(
      apiUrl(`/api/factory/cockpit/continuous-runs/${encodeURIComponent(campaignId)}/stop-after-current`),
      {
        method: 'POST',
        headers: { Accept: 'application/json' },
      },
    );
    const body = (await resp.json().catch(() => ({}))) as ContinuousRunCampaign & { detail?: string; error?: string };
    if (resp.ok) {
      return { ok: true, status: resp.status, campaign: body };
    }
    return {
      ok: false,
      status: resp.status,
      detail: body.detail || body.error || `HTTP ${resp.status}`,
    };
  },

  waveArtifactUrl(waveId: string, filename: string, row?: number | null): string {
    const query = row == null ? '' : `?row=${row}`;
    return apiUrl(`/api/factory/cockpit/waves/${encodeURIComponent(waveId)}/artifact/${encodeURIComponent(filename)}${query}`);
  },

  async fetchWaveArtifactText(waveId: string, filename: string): Promise<string> {
    const resp = await fetch(this.waveArtifactUrl(waveId, filename));
    if (!resp.ok) {
      throw new Error(`HTTP ${resp.status}`);
    }
    return await resp.text();
  },

  async getCcFactoryCatalog(signal?: AbortSignal): Promise<CcFactoryCatalogPayload> {
    return fetchJson<CcFactoryCatalogPayload>('/api/factory/cockpit/cc-factory/catalog', { signal });
  },

  async ingestExternalCcRecipe(
    payload: Record<string, unknown>,
  ): Promise<{ ok: boolean; status: number; preview?: CcIngestPreviewPayload; detail?: string }> {
    const resp = await fetch(apiUrl('/api/factory/cockpit/cc-factory/ingest'), {
      method: 'POST',
      headers: {
        Accept: 'application/json',
        'Content-Type': 'application/json',
      },
      body: JSON.stringify(payload),
    });
    const body = (await resp.json().catch(() => ({}))) as CcIngestPreviewPayload & { detail?: string; error?: string };
    if (resp.ok) {
      return { ok: true, status: resp.status, preview: body };
    }
    return {
      ok: false,
      status: resp.status,
      detail: body.detail || body.error || `HTTP ${resp.status}`,
    };
  },
};
