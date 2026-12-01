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
  title?: string;
  source?: 'ontology_example' | 'shipped_contract' | string;
  objective?: string;
  target?: string;
  has_sheet?: boolean;
};

export type IntentState = 'pending' | 'running' | 'succeeded' | 'failed' | 'rejected' | 'interrupted';

export type IntentStatus = {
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

export type IntentDetail = {
  id: string;
  status: IntentStatus;
  rounds: Array<{
    round: number;
    finished: boolean;
    layer?: string | null;
    passed?: boolean;
    errors?: unknown;
  }>;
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

export const intentApi = {
  environment: () => fetchJson<IntentEnvironment>('/api/factory/intent', '/environment'),
  presets: () => fetchJson<{ presets: IntentPreset[] }>('/api/factory/intent', '/presets'),
  runs: () => fetchJson<{ runs: IntentSummary[]; busy: string[] }>('/api/factory/intent', '/runs'),
  detail: (id: string) => fetchJson<IntentDetail>('/api/factory/intent', `/runs/${encodeURIComponent(id)}`),
  contractYamlUrl: (id: string) => `${getApiBase()}/api/factory/intent/runs/${encodeURIComponent(id)}/contract.yaml`,
  startPreset: (presetId: string) =>
    fetchJson<{ id: string }>('/api/factory/intent', '/runs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ preset_id: presetId }),
    }),
  startRequest: (payload: { text: string; slug?: string; target?: string; input_json?: JsonRecord }) =>
    fetchJson<{ id: string }>('/api/factory/intent', '/runs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
};

export const schedulerApi = {
  runs: () => fetchJson<{ runs: ScheduledRunSummary[]; active_controllers: string[] }>('/api/factory/scheduler', '/runs'),
  detail: (runId: string) => fetchJson<ScheduledRunDetail>('/api/factory/scheduler', `/runs/${encodeURIComponent(runId)}`),
  initFromPlan: (planId: string, intentRunId?: string | null) =>
    fetchJson<{ run_id: string; task_id: string; next_work: NextWork }>('/api/factory/scheduler', '/init', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        plan_id: planId,
        mode: 'rehearse',
        ...(intentRunId ? { intent_run_id: intentRunId } : {}),
      }),
    }),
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
