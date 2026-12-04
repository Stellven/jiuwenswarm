import { getApiBase } from '../../utils/env';
import type { JsonRecord } from './api';
import type { RequirementsEntry } from './planner/plannerApi';

export type IntentEnvironment = {
  ready: boolean;
  ontology_dir: string;
  target: string;
  summary: string;
  doctor_output: string;
  error?: string | null;
};

export type IntentPreset = {
  id: string;
  slug?: string;
  title?: string;
  source?: 'compiler_example' | 'ontology_example' | 'shipped_contract' | string;
  text?: string;
  objective?: string;
  target?: string;
  target_profile?: string;
  target_machine?: string;
  engine?: string;
  repo?: string;
  revision?: string;
  obligations_count?: number;
  has_sheet?: boolean;
  planner_problems?: string[];
};

export type SchedulerMode = 'live' | 'rehearse';

export type SchedulerEnvironment = {
  ready: boolean;
  ready_for_rehearse: boolean;
  ready_for_live: boolean;
  git_available: boolean;
  scheduler_available: boolean;
  scheduler_problems: string[];
  custom_runner_injected?: boolean;
  source_mirror_dir?: string | null;
  source_mirror_exists?: boolean;
  tlc_available?: boolean;
  replanner_configured: boolean;
  replanner_spec?: string | null;
  lab_mailbox_dir?: string;
  problems: string[];
};

export type IntentState = 'pending' | 'running' | 'succeeded' | 'failed' | 'rejected' | 'interrupted';

export type IntentStatus = {
  request_id?: string;
  state: IntentState;
  phase?: string | null;
  round?: number;
  error?: string | null;
  contract_id?: string | null;
  preset_id?: string | null;
  findings_count?: number;
  planner_compatible?: boolean;
  created?: number;
  started?: number;
  finished?: number;
};

export type IntentSummary = IntentStatus & { id: string };

export const documentRoles = ['reference', 'design_spec', 'paper', 'policy_note', 'benchmark_spec'] as const;
export const datasetRoles = ['validation_other', 'speed_prompts', 'quality_eval', 'calibration_ranking'] as const;
export const codeRoles = ['local_project', 'patched_engine', 'reference_impl'] as const;

export type IntentUpload = {
  filename: string;
  id?: string;
  role?: string;
  satisfies_need?: string;
  note?: string;
} & ({ content: string } | { content_base64: string });

type ResourceFile = {
  id: string;
  role: string;
  format?: string;
  size_bytes?: number;
  sha256?: string;
};

export type IntentWorkspaceResources = {
  documents?: ResourceFile[];
  datasets?: (ResourceFile & {
    record_count?: number;
    usage_scope?: 'smoke_only' | 'partial' | 'production_candidate';
    is_smoke_fixture?: boolean;
    scope_note?: string;
    satisfies_need?: string;
  })[];
  code_dir?: {
    id: string;
    role: string;
    dirty?: boolean;
    tree_or_diff_sha256?: string;
    manifest_sha256?: string;
  };
};

export type IntentToolCall = {
  round: number;
  kind: 'inspect_types' | 'read_doc' | 'check_digest';
  args_summary: string;
  ok: boolean;
  output_preview: string;
};

export type IntentRound = {
  round: number;
  finished: boolean;
  layer?: string | null;
  passed?: boolean | null;
  errors?: unknown;
  tool_calls?: IntentToolCall[];
};

export type IntentDetail = {
  id: string;
  status: IntentStatus;
  rounds: IntentRound[];
  workspace_resources?: IntentWorkspaceResources;
  tool_calls?: IntentToolCall[];
  request: JsonRecord | null;
  ground_yaml: string | null;
  decision_yaml: string | null;
  check_txt: string | null;
  sheet_txt: string | null;
  contract_yaml: string | null;
  contract_summary: Partial<RequirementsEntry> | null;
  planner_problems: string[];
  planner_compatible: boolean;
  record: JsonRecord | null;
};

export type NextWorkToFinalizeItem =
  | string
  | {
      node_id: string;
      node_contract?: string;
      objective?: string;
      slots?: string[];
    };

export type NextWorkRunnableItem =
  | string
  | {
      node_id: string;
      kind?: string;
      state?: string;
      title?: string;
      objective?: string;
      bound_ccs?: string[];
    };

export type NextWork = {
  runnable: NextWorkRunnableItem[];
  to_finalize: NextWorkToFinalizeItem[];
  waiting: Record<string, string[] | string>;
  done: string[];
  held: string[];
  failed?: string[];
  delivered: boolean;
};

export function frontierNodeId(item: NextWorkToFinalizeItem | NextWorkRunnableItem): string {
  return typeof item === 'string' ? item : item.node_id;
}

export type ScheduledRunSummary = {
  run_id: string;
  task_id: string;
  home_name: string;
  mode: string;
  created_at?: number;
  source_plan_id?: string | null;
  source_intent_id?: string | null;
  controller_running: boolean;
  paused: JsonRecord | null;
  finalized_count: number;
  counts: {
    runnable: number;
    to_finalize: number;
    waiting: number;
    done: number;
    held: number;
    delivered: boolean;
  };
};

export type DiffEntry = {
  path: string;
  before?: unknown;
  after?: unknown;
};

export type ScheduledNodeView = {
  node_id: string;
  kind?: string;
  title?: string;
  state?: string;
  depends_on: string[];
  hold?: JsonRecord | boolean | null;
  finalized: boolean;
  final_digest?: string | null;
  preliminary: JsonRecord | null;
  final: JsonRecord | null;
  diff: DiffEntry[];
  edits: JsonRecord | null;
  bound_ccs: string[];
  cc_versions: Record<string, string>;
  rationale?: string | null;
  refusals: Array<{
    id: string;
    created: number;
    outcome?: string;
    problems: string[];
    rationale?: string;
    by?: string;
  }>;
};

export type FinalReleaseView = {
  schema?: string;
  artifact_id?: string;
  release_digest: string;
  created?: number;
  source_bundle?: {
    name?: string;
    sha256?: string;
    bytes?: number;
    base_commit?: string;
    head_tree?: string;
    patch_sha256?: string;
    recipe?: string;
    target_platform?: string;
    repository?: string;
  } | null;
  image?: {
    manifest_digest?: string;
    config_digest?: string;
    index_digest?: string;
    platform?: JsonRecord;
    profile?: string;
    requires?: JsonRecord;
    executable_path?: string;
    executable_sha256?: string;
    entrypoint?: string[];
    repository?: string;
  } | null;
  pack?: {
    sha256?: string;
    members?: number;
    bytes?: number;
    first?: string;
    manifest_sha256?: string | null;
  } | null;
  launch?: {
    digest?: string;
    arms: Record<string, { argv?: string[]; env?: Record<string, string>; limits?: JsonRecord; mounts?: unknown }>;
  } | null;
  contract?: { id?: string; sha256?: string } | null;
  run_record_blob?: { name?: string; sha256?: string; size?: number } | null;
};

export type FinalLabReportView = {
  schema: string;
  evidence_id: string;
  created?: number;
  request_id?: string;
  package_id?: string;
  lab_task_id?: string;
  valid: boolean;
  verdict?: 'pass' | 'fail' | 'incomplete' | 'invalid' | string;
  outcome?: 'completed' | 'partial' | 'failed' | string;
  summary?: string;
  lab?: { name?: string; kind?: string; version?: string } | null;
  release_digest?: string | null;
  admission_id?: string | null;
  admitted_image?: JsonRecord | null;
  admitted_executable_sha256?: string | null;
  admitted_launch_digest?: string | null;
  arms: string[];
  metrics: string[];
  per_arm_metrics: Record<
    string,
    Record<string, { value?: number | null; unit?: string; test_id?: string; samples_count?: number | null }>
  >;
  request_metrics?: Array<{
    request: string | null;
    per_arm_metrics: FinalLabReportView['per_arm_metrics'];
  }>;
  results: JsonRecord[];
  checks: Array<{ test_id?: string; check?: string; arm?: string; verdict?: string; summary?: string; detail?: string }>;
  not_run: Array<{ test_id?: string; reason?: string }>;
  problems: string[];
};

export type TerminalDecisionView = {
  status: 'accepted' | 'rejected' | 'paused' | 'partial' | 'running' | 'pending';
  controller_outcome?: string | null;
  stop_reason?: string | null;
  summary?: string | null;
  action_type?: string | null;
  decision_rev?: number | null;
  evidence_refs: string[];
  decided_at?: number | null;
};

export type LabComparisonView = {
  control: { quantization: string; lab_request: string; container_peak_bytes: number | null };
  candidate: { quantization: string; lab_request: string; container_peak_bytes: number | null };
  metrics: Array<{
    workload: string;
    prompt_tokens: number;
    stock_mxfp4_cpu: { ttft_s: number; native_decode_tokens_s: number } | null;
    q2_k_s_hybrid: { ttft_s: number; native_decode_tokens_s: number };
    ttft_speedup?: number;
    decode_speedup?: number;
    exact_greedy_match?: boolean;
  }>;
};

export type FinalOutputsView = {
  release: FinalReleaseView | null;
  lab_delivery?: { request_id: string; package_id?: string; state: string } | null;
  lab_report: FinalLabReportView | null;
  lab_comparison?: LabComparisonView | null;
  lab_reference?: {
    request_id: string;
    verdict?: string;
    results: Array<{ request?: string; metric: string; unit: string; value: number }>;
  } | null;
  terminal_decision: TerminalDecisionView;
  run_record: {
    available: boolean;
    schema?: string;
    contract_id?: string;
    contract_sha256?: string;
    release_digest?: string | null;
    nodes_count?: number;
    checks_count?: number;
    planner_handoff?: JsonRecord | null;
    error?: string;
  };
  audit_links: {
    graph_json_url?: string | null;
    planner_bundle_url?: string | null;
    planner_footage_url?: string | null;
    intent_footage_url?: string | null;
    run_record_url: string;
  };
};

export type ScheduledRunDetail = {
  run_id: string;
  task_id: string;
  factory_home: string;
  mode: string;
  source_plan_id?: string | null;
  source_intent_id?: string | null;
  controller_running: boolean;
  paused: JsonRecord | null;
  task: JsonRecord | null;
  next_work: NextWork;
  graph: JsonRecord;
  nodes: ScheduledNodeView[];
  turns: JsonRecord[];
  attempts: Array<{ attempt_id: string; kind: string; state: string; created: number }>;
  tlc_provenance: {
    execution_model?: {
      max_parallel?: number;
      default_attempts?: number;
      limits?: Record<string, number>;
      exclusive?: Record<string, string[]>;
    } | null;
    verification?: {
      static_checks?: { passed?: boolean; warnings?: string[] };
      tlc?: { passed?: boolean; spec_sha256?: string; runs?: Array<{ run: string; passed: boolean; distinct_states?: number }> };
    } | null;
  };
  checkout?: {
    prepared?: boolean;
    origin?: string;
    path?: string;
    commit?: string;
    reason?: string;
  } | null;
  final_outputs?: FinalOutputsView;
};

export type FinalizeNodeResponse = {
  node_id: string;
  admitted: boolean;
  validated?: boolean;
  preview_only: boolean;
  brief: JsonRecord;
  proposal: JsonRecord | null;
  final_record?: JsonRecord | null;
  diff?: DiffEntry[];
  edits?: JsonRecord | null;
  bound_ccs?: string[];
  cc_versions?: Record<string, string>;
  problems?: string[];
  next_work: NextWork;
};

async function fetchJson<T>(prefix: string, path: string, init?: RequestInit): Promise<T> {
  const response = await fetch(`${getApiBase()}${prefix}${path}`, init);
  if (!response.ok) {
    const value = await response.json().catch(() => ({}));
    const detail = value.detail;
    if (detail && typeof detail === 'object') {
      const problems = Array.isArray(detail.problems) ? `: ${detail.problems.join('; ')}` : '';
      throw new Error(`${detail.message ?? response.statusText}${problems}`);
    }
    throw new Error(detail || `${response.status} ${response.statusText}`);
  }
  return response.json();
}

export type CapsuleSwarmResult = {
  proposal: {
    mechanism?: string;
    source_path: string;
    line: number;
    actor_job?: string;
    positive_case?: string;
    negative_case?: string;
    limits?: string;
  };
  review: {
    decision: 'reuse' | 'upgrade' | 'new' | 'defer' | 'extend' | 'discard' | 'investigate';
    reason: string;
    existing_cc?: string;
    existing_operation?: string;
    gap?: string;
    evidence_ids?: string[];
    next_test?: string;
  };
  proof: string;
  related_findings?: Array<{ repo: string; revision: string; run_id: string; mechanism: string }>;
};

export type CapsuleSwarmLane = {
  name: string;
  status: string;
  result?: CapsuleSwarmResult;
  error?: string | null;
};

export type CapsuleSwarmRun = {
  id: string;
  repo: string;
  status: string;
  revision?: string | null;
  created_at: number | string;
  lanes: CapsuleSwarmLane[];
  evidence?: Array<{
    name: string;
    kind: string;
    status: string;
    detail: string;
    artifact?: string | null;
    download?: string | null;
  }>;
  error?: string | null;
};

export type SwarmManufactureTarget = {
  factory_run_id: string;
  task_id: string;
  request_id: string;
  node_id: string;
  cc: string;
};

export type SwarmManufactureJob = SwarmManufactureTarget & {
  status: string;
  record_id?: string;
  job_id?: string;
  release?: string;
  registration_id?: string;
  reason?: string;
};

export type DiscoveryBuildJob = {
  job_id: string;
  status: 'queued' | 'running' | 'candidate_ready' | 'failed' | 'interrupted';
  stage: string;
  cc?: string | null;
  release?: string | null;
  error?: string | null;
  qualification?: { status: string; checks: { passed: boolean }[] } | null;
  artifacts: string[];
};

export const capsuleSwarmApi = {
  buildStatus: (id: string, lane: string, signal?: AbortSignal) =>
    fetchJson<{ job: DiscoveryBuildJob | null }>('/api/factory/capsule-swarm',
      `/${encodeURIComponent(id)}/build?${new URLSearchParams({ lane })}`, { signal, cache: 'no-store' }),
  build: (id: string, lane: string) =>
    fetchJson<DiscoveryBuildJob>('/api/factory/capsule-swarm', `/${encodeURIComponent(id)}/build`, {
      method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ lane }),
    }),
  buildArtifact: (id: string, lane: string, name: 'bundle.zip' | 'records.json') =>
    `${getApiBase()}/api/factory/capsule-swarm/${encodeURIComponent(id)}/build/artifacts/${name}?${new URLSearchParams({ lane })}`,
  runs: (signal: AbortSignal) =>
    fetchJson<{ runs: CapsuleSwarmRun[] }>('/api/factory/capsule-swarm', '', { signal, cache: 'no-store' }),
  evidenceUrl: (path?: string | null) =>
    path && /^\/api\/factory\/capsule-swarm\/evidence\/[a-f0-9]{64}$/.test(path) ? `${getApiBase()}${path}` : undefined,
  retry: (id: string) =>
    fetchJson<CapsuleSwarmRun>('/api/factory/capsule-swarm', `/${encodeURIComponent(id)}/retry`, { method: 'POST' }),
  manufactures: (id: string, lane: string, signal: AbortSignal) =>
    fetchJson<{ options: SwarmManufactureTarget[]; jobs: SwarmManufactureJob[] }>(
      '/api/factory/capsule-swarm',
      `/${encodeURIComponent(id)}/manufacture?${new URLSearchParams({ lane })}`,
      { signal, cache: 'no-store' },
    ),
  manufacture: (id: string, lane: string, target: SwarmManufactureTarget) =>
    fetchJson<SwarmManufactureJob>('/api/factory/capsule-swarm', `/${encodeURIComponent(id)}/manufacture`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ lane, factory_run_id: target.factory_run_id, request_id: target.request_id }),
    }),
  start: (repo: string) =>
    fetchJson<CapsuleSwarmRun>('/api/factory/capsule-swarm', '', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ repo }),
    }),
};

export const intentApi = {
  environment: () => fetchJson<IntentEnvironment>('/api/factory/intent', '/environment'),
  presets: () => fetchJson<{ presets: IntentPreset[] }>('/api/factory/intent', '/presets'),
  runs: () => fetchJson<{ runs: IntentSummary[]; busy: string[] }>('/api/factory/intent', '/runs'),
  detail: (id: string) => fetchJson<IntentDetail>('/api/factory/intent', `/runs/${encodeURIComponent(id)}`),
  contractYamlUrl: (id: string) => `${getApiBase()}/api/factory/intent/runs/${encodeURIComponent(id)}/contract.yaml`,
  footageUrl: (id: string) => `${getApiBase()}/api/factory/intent/runs/${encodeURIComponent(id)}/footage?format=jsonl`,
  startPreset: (presetId: string) =>
    fetchJson<{ id: string }>('/api/factory/intent', '/runs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ preset_id: presetId }),
    }),
  startRequest: (payload: {
    text?: string;
    docs?: IntentUpload[];
    datasets?: IntentUpload[];
    code_dir?: string | { path: string; id?: string; role?: string };
    task_dir?: string;
    slug?: string;
    target?: string;
    repo?: string;
    revision?: string;
    input_json?: JsonRecord;
  }) =>
    fetchJson<{ id: string }>('/api/factory/intent', '/runs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
};

export type SchedulerInputPlan = {
  task_id: string;
  seed: { rev: number; patch: JsonRecord };
  contract: JsonRecord | null;
};

export type ScheduledRunActivity = {
  started: number;
  ended: number | null;
  events: {
    id: string;
    time: number;
    seconds?: number | null;
    node_id?: string | null;
    kind: string;
    label: string;
    state?: string | null;
    subject?: string | null;
    reason?: string | string[] | null;
    receipt?: string | null;
    change?: { path?: string; replacements?: { old: string; new: string }[] };
    patch?: string;
  }[];
};

export const schedulerApi = {
  environment: () => fetchJson<SchedulerEnvironment>('/api/factory/scheduler', '/environment'),
  runs: () => fetchJson<{ runs: ScheduledRunSummary[]; active_controllers: string[] }>('/api/factory/scheduler', '/runs'),
  detail: (runId: string) => fetchJson<ScheduledRunDetail>('/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}`),
  activity: (runId: string) => fetchJson<ScheduledRunActivity>(
    '/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}/activity`,
  ),
  inputPlan: (runId: string) => fetchJson<SchedulerInputPlan>(
    '/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}/input-plan`,
  ),
  inputPlanUrl: (runId: string) =>
    `${getApiBase()}/api/factory/scheduler/runs/${encodeURIComponent(runId)}/input-plan`,
  runRecord: (runId: string) => fetchJson<JsonRecord>(
    '/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}/run-record`,
  ),
  runRecordUrl: (runId: string) =>
    `${getApiBase()}/api/factory/scheduler/runs/${encodeURIComponent(runId)}/run-record?download=true`,
  initFromPlan: (
    planId: string,
    intentRunId?: string | null,
    mode: SchedulerMode = 'live',
    prepareCheckout?: boolean,
  ) =>
    fetchJson<{ run_id: string; task_id: string; mode?: string; checkout?: JsonRecord; next_work: NextWork }>(
      '/api/factory/scheduler',
      '/init',
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          plan_id: planId,
          mode,
          ...(intentRunId ? { intent_run_id: intentRunId } : {}),
          ...(typeof prepareCheckout === 'boolean' ? { prepare_checkout: prepareCheckout } : {}),
        }),
      },
    ),
  initFromGraph: (graphJson: JsonRecord, intentRunId?: string | null) =>
    fetchJson<{ run_id: string; task_id: string; next_work: NextWork }>('/api/factory/scheduler', '/init', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        graph_json: graphJson,
        mode: 'rehearse',
        ...(intentRunId ? { intent_run_id: intentRunId } : {}),
      }),
    }),
  nodeBrief: (runId: string, nodeId: string) =>
    fetchJson<JsonRecord>('/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}/nodes/${encodeURIComponent(nodeId)}/brief`),
  finalize: (
    runId: string,
    payload: { node_id?: string; preview_only?: boolean; rationale?: string; final?: JsonRecord } = {},
  ) =>
    fetchJson<FinalizeNodeResponse>('/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}/finalize`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  startController: (runId: string) =>
    fetchJson<{ run_id: string; task_id: string; started: boolean }>('/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}/start`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: '{}',
    }),
  operator: (
    runId: string,
    payload: { action: 'pause' | 'resume' | 'hold' | 'release' | 'reopen'; node_id?: string; reason?: string },
  ) =>
    fetchJson<{ action: string; result: JsonRecord; next_work: NextWork }>('/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}/operator`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
};
