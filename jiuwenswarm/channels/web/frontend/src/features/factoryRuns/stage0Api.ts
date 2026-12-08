import type { JsonRecord } from './api';
import { fetchJson, isPdfFile, type HttpError, type IntentUpload } from './softwareFactoryApi';

export type Stage0State =
  | 'AWAIT_CONFIRMATION'
  | 'READY_TO_LOCK'
  | 'LOCKED'
  | 'HANDOFF_TO_STAGE1_COMPILER';

export type Stage0PolicyQuestion = {
  id: string;
  topic: string;
  status: string;
  summary: string;
};

export type Stage0TargetSummary = {
  id: string;
  title: string;
  model: string;
  model_title: string;
  model_weight_gib: number | null;
  model_weight_dec_gb: number | null;
  architecture_detail: string;
  hardware: string;
  hardware_title: string;
  environment: string;
  default_pool: string;
  allocatable_gib: number | null;
  spills_to_storage: boolean;
  blocking_gaps: number;
  conclusion: string;
  profile: string | null;
  planner_compatible: boolean;
  matching_harnesses: string[];
};

export type Stage0HarnessSummary = {
  config_name: string;
  model_alias: string;
  context_length: number | null;
  quality_tasks: string[];
  sha256: string;
};

export type Stage0TargetsResponse = {
  targets: Stage0TargetSummary[];
  harnesses: Stage0HarnessSummary[];
  planner_supported_profiles: string[];
  external_model_policy: Stage0PolicyQuestion;
};

export type Stage0Misfit = {
  pool: string;
  pool_kind?: string | null;
  used_by?: string[];
  model_weight_bytes?: number;
  model_weight_gib: number;
  model_weight_dec_gb?: number;
  pool_capacity_bytes?: number;
  pool_capacity_gib: number;
  pool_capacity_dec_gb?: number;
  capacity_is_allocatable?: boolean;
  deficit_bytes?: number;
  deficit_gib: number;
  slow_pools?: string[];
};

export type Stage0ProbedFact = {
  id: string;
  label: string;
  value: unknown;
  unit?: string | null;
  provenance_class: string;
  source_ref: string;
};

export type Stage0PlannerSeam = {
  profile: string | null;
  planner_compatible: boolean;
  reason?: string;
};

export type Stage0SystemFacts = {
  target: string | null;
  model: string | null;
  model_title: string | null;
  model_weight_bytes?: number | null;
  model_weight_gib: number | null;
  model_weight_dec_gb: number | null;
  architecture_detail?: string | null;
  checkpoint?: string | null;
  hardware: string | null;
  hardware_title: string | null;
  environment: string | null;
  allocatable_gib: number | null;
  pool_capacity_bytes?: number | null;
  default_pool: string;
  engine: {
    name: string;
    repository: string;
    revision: string;
  };
  harness?: JsonRecord | null;
  harness_applied?: boolean;
  unknown_model_tokens?: string[];
  misfits: Stage0Misfit[];
  probed_facts: Stage0ProbedFact[];
  planner_seam?: Stage0PlannerSeam | null;
};

export type Stage0AdvisorPatch = {
  mode?: string;
  freedom?: string;
  safety_bar?: string;
  memory_limit?: string;
  context_length?: number | string;
  streaming?: boolean;
  harness?: string;
};

export type Stage0AdvisorOption = {
  id: string;
  title: string;
  summary: string;
  recommended: boolean;
  mode: string;
  freedom: string;
  safety_bar: string;
  memory_tradeoff: string;
  speed_expectation: string;
  pros: string[];
  cons: string[];
  fact_refs: string[];
  patch: Stage0AdvisorPatch;
};

export type Stage0QuestionOption = {
  id: string;
  label: string;
  description?: string;
  recommended?: boolean;
  patch?: Stage0AdvisorPatch;
  anchors?: Record<string, string | number | boolean | null>;
};

export type Stage0Question = {
  id: string;
  kind: string;
  impact: number | 'high' | 'medium' | 'low' | string;
  blocking: boolean;
  recommended_option_id?: string | null;
  prompt: string;
  detail?: string;
  options: Stage0QuestionOption[];
};

export type Stage0ResolvedField = {
  value: unknown;
  provenance_class: string;
  source_ref: string;
  quote?: string | null;
};

export type Stage0Conflict = {
  id: string;
  kind: string;
  harness_config: string;
  catalog_target: string;
  recommended?: string;
  dimensions: Array<{
    dimension: string;
    harness_value: string;
    catalog_value: string;
  }>;
};

export type Stage0FoldedDefault = {
  field: string;
  value: unknown;
  reason: string;
  provenance_class: string;
};

export type Stage0RejectedExtraction = {
  field: string;
  reason: string;
  provenance_class?: string;
  quote?: string;
};

export type Stage0OverlayIssue = {
  kind: string;
  blocking: boolean;
  path: string;
  message: string;
  owner?: string;
};

export type Stage0OverlayCheck = {
  target: string;
  ok: boolean;
  exit_code: number;
  conclusion: string;
  load_errors?: Stage0OverlayIssue[];
  schema_errors?: Stage0OverlayIssue[];
  blocking_issues: Stage0OverlayIssue[];
  nonblocking_issues?: Stage0OverlayIssue[];
  left_open?: unknown[];
  mechanisms?: JsonRecord;
  misfits?: Stage0Misfit[];
};

export type Stage0Digests = {
  spec_id: string;
  plan_sha256: string;
  target_sha256: string;
  task_input_sha256: string;
  overlay_sha256?: string;
};

export type Stage0Plan = {
  schema: string;
  plan_id: string;
  slug: string;
  raw_text: string;
  state: Stage0State;
  state_history: string[];
  blocked_reason?: string | null;
  system_facts: Stage0SystemFacts;
  intent_choices: JsonRecord;
  fields: Record<string, Stage0ResolvedField>;
  conflicts: Stage0Conflict[];
  advisor_source: string;
  advisor_options: Stage0AdvisorOption[];
  questions: Stage0Question[];
  total_blocking_questions: number;
  folded_defaults: Stage0FoldedDefault[];
  rejected_extractions: Stage0RejectedExtraction[];
  open_policy_questions: Stage0PolicyQuestion[];
  answers: Record<string, unknown>;
  overlay_check?: Stage0OverlayCheck | null;
  digests?: Stage0Digests | null;
};

export type Stage0Session = {
  id: string;
  created: number;
  updated: number;
  locked: boolean;
  compiled_intent_id: string | null;
  state: Stage0State;
  stage0_plan: Stage0Plan;
  target_yaml: string | null;
  task_input: JsonRecord | null;
  overlay_check: Stage0OverlayCheck | null;
  digests: Stage0Digests | null;
};

export type Stage0RunSummary = {
  session_id: string;
  spec_id: string;
  digests?: Stage0Digests | null;
  planner_seam?: Stage0PlannerSeam | null;
  overlay_conclusion?: string | null;
  mode?: string | null;
  freedom?: string | null;
  safety_bar?: string | null;
};

export type Stage0PlanDoc = {
  filename: string;
  id?: string;
  excerpt?: string;
};

export type Stage0PlanPayload = {
  text: string;
  session_id?: string;
  slug?: string;
  target?: string;
  model?: string;
  repo?: string;
  revision?: string;
  harness?: string;
  docs?: Stage0PlanDoc[];
  harness_toml?: { filename: string; content: string };
  answers?: Record<string, unknown>;
};

export type Stage0ConfirmPayload = {
  answers?: Record<string, unknown>;
  text?: string;
  lock?: boolean;
};

export type Stage0CompilePayload = {
  code_dir?: string | { path: string; id?: string; role?: string };
  docs?: IntentUpload[];
  datasets?: IntentUpload[];
};

export type Stage0CompileResponse = {
  id: string;
  stage0_session_id: string;
  spec_id: string;
};

const INTENT_PREFIX = '/api/factory/intent';
const JSON_HEADERS = { 'Content-Type': 'application/json' };
const PLAN_DOC_EXCERPT_CHARS = 8000;

export async function readPlanDocs(files: File[]): Promise<Stage0PlanDoc[]> {
  return Promise.all(
    files.map(async (file) => {
      if (isPdfFile(file)) return { filename: file.name };
      const excerpt = (await file.text()).slice(0, PLAN_DOC_EXCERPT_CHARS);
      return excerpt ? { filename: file.name, excerpt } : { filename: file.name };
    }),
  );
}

export function extractOverlayFromError(err: unknown): Stage0OverlayCheck | null {
  const detail = (err as HttpError | null)?.detail;
  if (detail && typeof detail === 'object' && 'overlay_check' in detail) {
    const check = (detail as { overlay_check?: unknown }).overlay_check;
    if (check && typeof check === 'object' && 'ok' in check) return check as Stage0OverlayCheck;
  }
  return null;
}

export const stage0Api = {
  listTargets: () => fetchJson<Stage0TargetsResponse>(INTENT_PREFIX, '/targets'),
  createPlan: (payload: Stage0PlanPayload) =>
    fetchJson<Stage0Session>(INTENT_PREFIX, '/stage0/plan', {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(payload),
    }),
  confirmSession: (sessionId: string, payload: Stage0ConfirmPayload) =>
    fetchJson<Stage0Session>(INTENT_PREFIX, `/stage0/${encodeURIComponent(sessionId)}/confirm`, {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(payload),
    }),
  compileSession: (sessionId: string, payload: Stage0CompilePayload = {}) =>
    fetchJson<Stage0CompileResponse>(INTENT_PREFIX, `/stage0/${encodeURIComponent(sessionId)}/compile`, {
      method: 'POST',
      headers: JSON_HEADERS,
      body: JSON.stringify(payload),
    }),
};
