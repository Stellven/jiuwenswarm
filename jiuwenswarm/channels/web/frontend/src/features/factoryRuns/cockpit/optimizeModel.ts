/**
 * Pure presentation & chat-driven Intent Compiler intake model for Simple User Mode
 * ("Optimize My Model", Issue #477). Kept DOM-free for direct Node unit testing.
 */
import type {
  CockpitModelEntry,
  CockpitSnapshot,
  ContinuousRunCampaign,
} from './cockpitApi';
import {
  describeWaveErrorRemediation,
  sortModelsForTargetProfile,
  type HardwareProfileId,
} from './cockpitModel';

export type SimpleBudgetPresetId = 'quick' | 'balanced' | 'deep';

export interface SimpleBudgetPreset {
  id: SimpleBudgetPresetId;
  label: string;
  durationHint: string;
  iterationsK: number;
  deliveriesPerRun: number;
  dimensionShape: { C: number; D: number; R: number };
}

export const SIMPLE_BUDGET_PRESETS: Record<SimpleBudgetPresetId, SimpleBudgetPreset> = {
  quick: {
    id: 'quick',
    label: 'Quick (~15 min)',
    durationHint: '1 round · 8 trials',
    iterationsK: 1,
    deliveriesPerRun: 8,
    dimensionShape: { C: 4, D: 1, R: 2 },
  },
  balanced: {
    id: 'balanced',
    label: 'Balanced (~45 min)',
    durationHint: '2 rounds · 16 trials/round',
    iterationsK: 2,
    deliveriesPerRun: 16,
    dimensionShape: { C: 4, D: 2, R: 2 },
  },
  deep: {
    id: 'deep',
    label: 'Deep (~2 hrs)',
    durationHint: '3 rounds · 32 trials/round',
    iterationsK: 3,
    deliveriesPerRun: 32,
    dimensionShape: { C: 8, D: 1, R: 4 },
  },
};

export interface SimpleHardwareOption {
  id: HardwareProfileId;
  label: string;
  shortLabel: string;
}

export const SIMPLE_HARDWARE_OPTIONS: SimpleHardwareOption[] = [
  {
    id: 'bluezone-sm89',
    label: 'Bluezone (2x RTX 4080 SUPER)',
    shortLabel: 'Bluezone 2x RTX 4080 SUPER',
  },
  {
    id: 'spark-gb10',
    label: 'DGX Spark (GB10 Unified Memory)',
    shortLabel: 'DGX Spark GB10',
  },
];

export interface SimpleOptimizationPlan {
  targetProfile: HardwareProfileId;
  modelId: string;
  modelLabel: string;
  goal: string;
  preserveParity: boolean;
  budgetId: SimpleBudgetPresetId;
}

export interface ClarificationChoice {
  label: string;
  patch: Partial<SimpleOptimizationPlan>;
  replySummary: string;
}

export interface IntentChatParseResult {
  plan: SimpleOptimizationPlan;
  assistantReply: string;
  needsClarification: boolean;
  clarificationChoices?: ClarificationChoice[];
}

export function defaultSimplePlan(
  models: CockpitModelEntry[],
  targetProfile: HardwareProfileId = 'bluezone-sm89',
): SimpleOptimizationPlan {
  const compatible = models.filter(
    (m) => m.compatible_targets.length === 0 || m.compatible_targets.includes(targetProfile),
  );
  const sorted = sortModelsForTargetProfile(compatible.length > 0 ? compatible : models, targetProfile);
  const primary = sorted[0];
  const modelId = primary?.model_id ?? (targetProfile === 'bluezone-sm89' ? 'model/granite-4.0-h-tiny' : 'model/mimo-v2.6-flash-mopd');
  const modelLabel = primary?.label ?? (targetProfile === 'bluezone-sm89' ? 'IBM Granite-4.0-H-Tiny' : 'MiMo-V2.6-Flash-MOPD');
  const hwLabel = SIMPLE_HARDWARE_OPTIONS.find((h) => h.id === targetProfile)?.shortLabel ?? targetProfile;
  return {
    targetProfile,
    modelId,
    modelLabel,
    goal: `Speed up ${modelLabel} on ${hwLabel} while keeping exact output accuracy.`,
    preserveParity: true,
    budgetId: 'quick',
  };
}

/**
 * Conversational Intent Compiler intake parser for Simple User Mode (#477).
 * Extracts Model, Target Machine, Goal/Parity, and Time Budget from plain-English chat
 * and raises a concise clarifying question only when ambiguous or conflicting.
 */
export function parseOptimizeChatMessage(
  rawMessage: string,
  models: CockpitModelEntry[],
  current: SimpleOptimizationPlan,
): IntentChatParseResult {
  const text = rawMessage.trim();
  const low = text.toLowerCase();

  let targetProfile: HardwareProfileId = current.targetProfile;
  let explicitHardware = false;
  if (/\b(bluezone|4080|rtx|sm89|sm_89)\b/i.test(low)) {
    targetProfile = 'bluezone-sm89';
    explicitHardware = true;
  } else if (/\b(spark|gb10|blackwell|dgx)\b/i.test(low)) {
    targetProfile = 'spark-gb10';
    explicitHardware = true;
  }

  // Budget inference from natural time mentions
  let budgetId: SimpleBudgetPresetId = current.budgetId;
  if (/\b(5|10|15|20)\s*(min|mins|minute|minutes)\b|\bquick\b|\bfast check\b/i.test(low)) {
    budgetId = 'quick';
  } else if (/\b(30|45|60)\s*(min|mins|minute|minutes)\b|\b1\s*(hr|hour)\b|\bbalanced\b/i.test(low)) {
    budgetId = 'balanced';
  } else if (/\b([2-9]|overnight|deep|thorough|max)\s*(hr|hrs|hour|hours)?\b/i.test(low) && /(hour|hr|overnight|deep|thorough)/i.test(low)) {
    budgetId = 'deep';
  }

  const preserveParity = !/\b(allow|accept)\s+(lossy|approximate|lower accuracy)\b/i.test(low);

  // Detect conflicting quantization requests (mirrors Intent Compiler clarification_required)
  const quantMatches = [...new Set((low.match(/\b(q4_k_m|q4_k|q4|q2_k|q2|iq2_xs|mxfp4|fp16)\b/g) ?? []).map((q) => q.replace(/_k.*/, '')))];
  if (quantMatches.length >= 2) {
    const hwLabel = SIMPLE_HARDWARE_OPTIONS.find((h) => h.id === targetProfile)?.shortLabel ?? targetProfile;
    return {
      plan: { ...current, targetProfile, budgetId, preserveParity },
      needsClarification: true,
      assistantReply:
        `I noticed multiple weight formats (${quantMatches.map((q) => q.toUpperCase()).join(' and ')}) in your message. ` +
        `Should I keep the pinned format automatically on ${hwLabel} so exact accuracy stays verified?`,
      clarificationChoices: [
        {
          label: 'Use pinned format automatically (Recommended)',
          patch: {
            targetProfile,
            budgetId,
            preserveParity: true,
            goal: `Speed up ${current.modelLabel} on ${hwLabel} using the pinned format while keeping exact output accuracy.`,
          },
          replySummary: `Locked in ${current.modelLabel} on ${hwLabel} with automatic pinned format and exact accuracy verification.`,
        },
        {
          label: 'Prioritize maximum speed on Q2_K',
          patch: {
            targetProfile,
            budgetId,
            preserveParity: true,
            goal: `Maximize ${current.modelLabel} decode speed on ${hwLabel} using Q2_K with verified accuracy.`,
          },
          replySummary: `Updated goal to optimize ${current.modelLabel} on ${hwLabel} (Q2_K) with verified accuracy.`,
        },
      ],
    };
  }

  // Match requested model against live catalog
  const compatible = models.filter(
    (m) => m.compatible_targets.length === 0 || m.compatible_targets.includes(targetProfile),
  );
  const sorted = sortModelsForTargetProfile(compatible.length > 0 ? compatible : models, targetProfile);

  let matchedModel: CockpitModelEntry | undefined;
  let explicitModel = false;
  if (/\blfm\s*2\.?5|24b\b/i.test(low)) {
    explicitModel = true;
    matchedModel = sorted.find((m) => m.model_id.toLowerCase().includes('lfm2.5-24b'))
      ?? models.find((m) => m.model_id.toLowerCase().includes('lfm2.5-24b'));
  } else if (/\bmimo\b/i.test(low)) {
    explicitModel = true;
    matchedModel = sorted.find((m) => m.model_id.toLowerCase().includes('mimo'))
      ?? models.find((m) => m.model_id.toLowerCase().includes('mimo'));
    if (!explicitHardware) targetProfile = 'spark-gb10';
  } else if (/\bgranite\b/i.test(low)) {
    explicitModel = true;
    matchedModel = sorted.find((m) => m.model_id.toLowerCase().includes('granite-4.0-h-tiny'))
      ?? sorted.find((m) => m.model_id.toLowerCase().includes('granite'));
  } else if (/\bqwen\b/i.test(low)) {
    explicitModel = true;
    matchedModel = sorted.find((m) => m.model_id.toLowerCase().includes('qwen'))
      ?? models.find((m) => m.model_id.toLowerCase().includes('qwen'));
  }

  // Ambiguous generic prompt with neither model nor hardware mentioned -> friendly clarification!
  const mentionsUnrecognizedModel = /\b(llama[- ]?3|deepseek|mistral|phi[- ]?3|gemma)\b/i.test(low);
  if (mentionsUnrecognizedModel || (!explicitModel && !explicitHardware && text.length < 28 && !/\b(speed|faster|latency|optimize)\b/i.test(low))) {
    const primary = sorted[0];
    const alt = sorted[1];
    const choices: ClarificationChoice[] = [
      {
        label: `Optimize ${primary?.label ?? 'IBM Granite-4.0-H-Tiny'} on Bluezone (Recommended)`,
        patch: {
          targetProfile: 'bluezone-sm89',
          modelId: primary?.model_id ?? 'model/granite-4.0-h-tiny',
          modelLabel: primary?.label ?? 'IBM Granite-4.0-H-Tiny',
          budgetId,
          preserveParity: true,
          goal: `Speed up ${primary?.label ?? 'IBM Granite-4.0-H-Tiny'} on Bluezone 2x RTX 4080 SUPER while keeping exact output accuracy.`,
        },
        replySummary: `Ready to optimize ${primary?.label ?? 'IBM Granite-4.0-H-Tiny'} on Bluezone 2x RTX 4080 SUPER.`,
      },
    ];
    if (alt) {
      choices.push({
        label: `Use ${alt.label} instead`,
        patch: {
          targetProfile: 'bluezone-sm89',
          modelId: alt.model_id,
          modelLabel: alt.label,
          budgetId,
          preserveParity: true,
          goal: `Speed up ${alt.label} on Bluezone 2x RTX 4080 SUPER while keeping exact output accuracy.`,
        },
        replySummary: `Ready to optimize ${alt.label} on Bluezone 2x RTX 4080 SUPER.`,
      });
    }
    return {
      plan: { ...current, targetProfile, budgetId, preserveParity },
      needsClarification: true,
      assistantReply: mentionsUnrecognizedModel
        ? 'That model is not staged on this machine yet. Which ready model would you like to optimize now?'
        : 'Which model and machine would you like me to optimize?',
      clarificationChoices: choices,
    };
  }

  const chosen = matchedModel ?? sorted.find((m) => m.model_id === current.modelId) ?? sorted[0];
  const modelId = chosen?.model_id ?? current.modelId;
  const modelLabel = chosen?.label ?? current.modelLabel;
  const hwLabel = SIMPLE_HARDWARE_OPTIONS.find((h) => h.id === targetProfile)?.shortLabel ?? targetProfile;
  const budget = SIMPLE_BUDGET_PRESETS[budgetId];

  const nextPlan: SimpleOptimizationPlan = {
    targetProfile,
    modelId,
    modelLabel,
    goal: text,
    preserveParity,
    budgetId,
  };

  return {
    plan: nextPlan,
    needsClarification: false,
    assistantReply:
      `Got it — I prepared an optimization plan for ${modelLabel} on ${hwLabel} ` +
      `(${budget.label}, ${preserveParity ? 'exact accuracy verified' : 'relaxed accuracy'}). ` +
      'Review the card below and click Start Optimization when ready.',
  };
}

export type SimpleStageKey = 'idle' | 'preparing' | 'designing' | 'testing' | 'ready' | 'failed' | 'clarification';

export interface SimpleProgressState {
  stage: SimpleStageKey;
  activeStepIndex: number; // -1 idle, 0 Preparing, 1 Designing, 2 Testing, 3 Ready
  headline: string;
  detail: string;
  isRunning: boolean;
  errorMessage: string | null;
  remediationHint: string | null;
}

export interface ClarificationFollowUp {
  question: string;
  choices: ClarificationChoice[];
}

export function extractClarificationFollowUp(params: {
  campaign?: ContinuousRunCampaign | null;
  errorText?: string | null;
  errorCode?: string | null;
  currentPlan: SimpleOptimizationPlan;
  models: CockpitModelEntry[];
}): ClarificationFollowUp | null {
  const { campaign, errorText, errorCode, currentPlan, models } = params;
  const lastAttempt = campaign?.wave_attempts?.[campaign.wave_attempts.length - 1];
  const combinedCode = `${errorCode ?? ''} ${campaign?.error_id ?? ''} ${lastAttempt?.error_id ?? ''}`.toLowerCase();
  const combinedText = `${errorText ?? ''} ${campaign?.error ?? ''} ${lastAttempt?.reason ?? ''}`.trim();
  const isClarification =
    String(campaign?.status || '').toLowerCase() === 'clarification_required' ||
    combinedCode.includes('clarification_required') ||
    /clarification_required|clarification is required|mismatches target|conflicts with the target/i.test(combinedText);
  if (!isClarification) return null;

  const hwLabel = SIMPLE_HARDWARE_OPTIONS.find((h) => h.id === currentPlan.targetProfile)?.shortLabel ?? currentPlan.targetProfile;
  const compatible = sortModelsForTargetProfile(
    models.filter((m) => m.compatible_targets.length === 0 || m.compatible_targets.includes(currentPlan.targetProfile)),
    currentPlan.targetProfile,
  );
  const altModel = compatible.find((m) => m.model_id !== currentPlan.modelId);
  const choices: ClarificationChoice[] = [
    {
      label: `Optimize ${currentPlan.modelLabel} with automatic format (Recommended)`,
      patch: {
        targetProfile: currentPlan.targetProfile,
        modelId: currentPlan.modelId,
        modelLabel: currentPlan.modelLabel,
        preserveParity: true,
        goal: `Speed up ${currentPlan.modelLabel} on ${hwLabel} using the automatic target format while keeping exact output accuracy.`,
      },
      replySummary: `Aligned your goal with ${currentPlan.modelLabel} on ${hwLabel} using automatic target format. Click Start Optimization to continue.`,
    },
  ];
  if (altModel) {
    choices.push({
      label: `Switch to ${altModel.label}`,
      patch: {
        targetProfile: currentPlan.targetProfile,
        modelId: altModel.model_id,
        modelLabel: altModel.label,
        preserveParity: true,
        goal: `Speed up ${altModel.label} on ${hwLabel} while keeping exact output accuracy.`,
      },
      replySummary: `Switched your plan to ${altModel.label} on ${hwLabel}. Click Start Optimization when ready.`,
    });
  }
  const cleanedPrompt = combinedText
    .replace(/^clarification_required\s*[:\-–—]?\s*/i, '')
    .trim();
  const question =
    cleanedPrompt.length >= 12 && !/^clarification_required$/i.test(cleanedPrompt)
      ? cleanedPrompt
      : 'Before I run the optimization, your goal wording conflicted with the selected model or hardware format. How would you like to proceed?';
  return {
    question,
    choices,
  };
}

export function deriveSimpleProgressState(
  campaign: ContinuousRunCampaign | null | undefined,
  blockerMessage?: string | null,
): SimpleProgressState {
  if (!campaign) {
    return {
      stage: 'idle',
      activeStepIndex: -1,
      headline: 'Ready to optimize',
      detail: blockerMessage
        ? 'Connect your GPU Lab or configure your environment to start an optimization.'
        : 'Choose your model and goal above, then click Start Optimization.',
      isRunning: false,
      errorMessage: blockerMessage ?? null,
      remediationHint: null,
    };
  }

  const status = String(campaign.status || '').toLowerCase();
  const phase = String(campaign.phase || '').toLowerCase();
  const bp = campaign.batch_progress;
  const lastAttempt = campaign.wave_attempts?.[campaign.wave_attempts.length - 1];
  const lastStage = String(lastAttempt?.stage || '').toLowerCase();

  if (status === 'completed') {
    return {
      stage: 'ready',
      activeStepIndex: 3,
      headline: 'Optimization complete',
      detail: `Finished ${campaign.completed_iterations || campaign.iterations_k} round(s) with verified GPU measurements.`,
      isRunning: false,
      errorMessage: null,
      remediationHint: null,
    };
  }

  if (
    status === 'clarification_required' ||
    String(lastAttempt?.error_id || '').toLowerCase() === 'intent_clarification_required' ||
    String(campaign.error_id || '').toLowerCase() === 'intent_clarification_required'
  ) {
    const rawMsg =
      campaign.error ||
      lastAttempt?.reason ||
      'Quick clarification needed before launching: confirm your model and format above.';
    return {
      stage: 'clarification',
      activeStepIndex: 0,
      headline: 'Quick clarification needed',
      detail: rawMsg,
      isRunning: false,
      errorMessage: null,
      remediationHint:
        'Pick one of the follow-up options in Step 1 above (or adjust your goal to match the selected model), then click Start Optimization.',
    };
  }

  if (status === 'failed' || status === 'stopped_gracefully') {
    const rawErr = campaign.error || lastAttempt?.reason || 'The optimization run did not complete.';
    const hint = describeWaveErrorRemediation({
      stage: lastAttempt?.stage,
      errorId: lastAttempt?.error_id,
      reason: rawErr,
      exitCode: lastAttempt?.exit_code,
    });
    return {
      stage: 'failed',
      activeStepIndex: lastStage === 'lab' ? 2 : lastStage === 'planner' || lastStage === 'factory' ? 1 : 0,
      headline: status === 'stopped_gracefully' ? 'Optimization stopped' : 'Optimization paused with an issue',
      detail: rawErr,
      isRunning: false,
      errorMessage: rawErr,
      remediationHint: hint,
    };
  }

  // Active / running campaign
  if (
    (bp && (bp.tier1_completed > 0 || bp.tier2_completed > 0)) ||
    phase.includes('lab') ||
    lastStage === 'lab'
  ) {
    const tested = bp ? `${bp.tier2_completed || bp.tier1_completed} of ${bp.tier2_total || bp.tier1_total} candidates measured` : 'Measuring speed and accuracy on GPU';
    return {
      stage: 'testing',
      activeStepIndex: 2,
      headline: 'Testing on GPU',
      detail: `Round ${campaign.current_iteration} of ${campaign.iterations_k} · ${tested}`,
      isRunning: true,
      errorMessage: null,
      remediationHint: null,
    };
  }

  if (
    phase.includes('plan') ||
    phase.includes('factory') ||
    phase.includes('build') ||
    lastStage === 'planner' ||
    lastStage === 'factory' ||
    (bp && bp.planning_batch_current > 0)
  ) {
    return {
      stage: 'designing',
      activeStepIndex: 1,
      headline: 'Designing Optimizations',
      detail: `Round ${campaign.current_iteration} of ${campaign.iterations_k} · Generating and compiling faster inference variants`,
      isRunning: true,
      errorMessage: null,
      remediationHint: null,
    };
  }

  return {
    stage: 'preparing',
    activeStepIndex: 0,
    headline: 'Preparing',
    detail: `Round ${campaign.current_iteration} of ${campaign.iterations_k} · Validating model, hardware target, and baseline`,
    isRunning: true,
    errorMessage: null,
    remediationHint: null,
  };
}

export interface SimpleOptimizationResult {
  beforeTokS: number;
  afterTokS: number;
  speedupX: number;
  parityVerified: boolean;
  modelLabel: string;
  hardwareLabel: string;
  updatedAtIso: string | null;
}

export function extractBestSimpleResult(
  snapshot: CockpitSnapshot | null,
  targetProfile: HardwareProfileId,
): SimpleOptimizationResult | null {
  const waves = snapshot?.cdr_waves?.waves ?? [];
  const scoped = waves.filter(
    (w) =>
      w.target_profile === targetProfile &&
      typeof w.best_decode_tok_s === 'number' &&
      w.best_decode_tok_s > 0 &&
      typeof w.stock_baseline_decode === 'number' &&
      w.stock_baseline_decode > 0,
  );
  if (scoped.length === 0) return null;

  const bestWave = scoped.reduce((best, cur) =>
    (cur.best_decode_tok_s ?? 0) > (best.best_decode_tok_s ?? 0) ? cur : best,
  );
  const beforeTokS = bestWave.stock_baseline_decode!;
  const afterTokS = bestWave.best_decode_tok_s!;
  const speedupX = bestWave.best_speedup_x ?? Number((afterTokS / beforeTokS).toFixed(2));
  const bestCandidate = bestWave.candidates.find((c) => c.id === bestWave.best_candidate_id)
    ?? bestWave.candidates.find((c) => c.decode_tok_s === afterTokS);
  const parityVerified = bestCandidate ? bestCandidate.parity !== false && bestCandidate.stage1 !== false : true;
  const hwLabel = SIMPLE_HARDWARE_OPTIONS.find((h) => h.id === targetProfile)?.shortLabel ?? targetProfile;

  return {
    beforeTokS,
    afterTokS,
    speedupX,
    parityVerified,
    modelLabel: bestWave.model && bestWave.model !== 'unknown' ? bestWave.model : 'IBM Granite-4.0-H-Tiny',
    hardwareLabel: hwLabel,
    updatedAtIso: bestWave.updated_at_iso ?? null,
  };
}

export interface SimpleImprovementRow {
  modelLabel: string;
  hardwareLabel: string;
  beforeTokS: number;
  afterTokS: number;
  speedupX: number;
  parityVerified: boolean;
  updatedAtIso: string | null;
}

export function extractRecentSimpleImprovements(
  snapshot: CockpitSnapshot | null,
  targetProfile: HardwareProfileId,
  limit = 4,
): SimpleImprovementRow[] {
  const waves = snapshot?.cdr_waves?.waves ?? [];
  const hwLabel = SIMPLE_HARDWARE_OPTIONS.find((h) => h.id === targetProfile)?.shortLabel ?? targetProfile;
  const rows: SimpleImprovementRow[] = [];

  for (const w of waves) {
    if (w.target_profile !== targetProfile) continue;
    if (typeof w.best_decode_tok_s !== 'number' || w.best_decode_tok_s <= 0) continue;
    if (typeof w.stock_baseline_decode !== 'number' || w.stock_baseline_decode <= 0) continue;
    const beforeTokS = w.stock_baseline_decode;
    const afterTokS = w.best_decode_tok_s;
    const speedupX = w.best_speedup_x ?? Number((afterTokS / beforeTokS).toFixed(2));
    const bestCandidate =
      w.candidates.find((c) => c.id === w.best_candidate_id) ??
      w.candidates.find((c) => c.decode_tok_s === afterTokS);
    const parityVerified = bestCandidate ? bestCandidate.parity !== false && bestCandidate.stage1 !== false : true;
    rows.push({
      modelLabel: w.model && w.model !== 'unknown' ? w.model : (hwLabel || w.target_profile || 'Model'),
      hardwareLabel: hwLabel,
      beforeTokS,
      afterTokS,
      speedupX,
      parityVerified,
      updatedAtIso: w.updated_at_iso ?? null,
    });
  }

  rows.sort((a, b) => {
    const tA = a.updatedAtIso ? Date.parse(a.updatedAtIso) : 0;
    const tB = b.updatedAtIso ? Date.parse(b.updatedAtIso) : 0;
    if (tB !== tA) return tB - tA;
    return b.afterTokS - a.afterTokS;
  });

  return rows.slice(0, Math.max(1, limit));
}
