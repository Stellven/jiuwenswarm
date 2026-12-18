import { useEffect, useMemo, useState } from 'react';
import { Copy, Play, Repeat, Square } from 'lucide-react';
import {
  cockpitApi,
  type CdrWavesPayload,
  type CockpitModelCatalogPayload,
  type CockpitPreflightPayload,
  type ContinuousRunCampaign,
  type ContinuousRunsPayload,
} from './cockpitApi';
import {
  HARDWARE_MODEL_PROFILES,
  buildContinuousRunSchedule,
  describeWaveErrorRemediation,
  formatHumanCampaignLabel,
  matchesBenchmarkScope,
  sortModelsForTargetProfile,
  type HardwareProfileId,
} from './cockpitModel';
import { CopyableIdBadge } from './CopyableIdBadge';
import { getApiBase, isTailnetCockpit } from '../../../utils/env';

interface CdrWaveIntakeCardProps {
  cdrWaves?: CdrWavesPayload | null;
  continuousRuns?: ContinuousRunsPayload | null;
  defaultProfile?: HardwareProfileId;
  initialParentWinner?: string;
  initialContinuousMode?: boolean;
}

const PRESET_SHAPES = ['auto', '4x2x2', '8x2x4', '1x2x8'] as const;
const PRESET_ITERATIONS = [4, 8, 12, 16] as const;
const FALLBACK_WEIGHT_QUANTS = [
  'Q4_K_M', 'Q4_K_S', 'Q5_K_M', 'Q5_K_S', 'Q6_K', 'Q8_0',
  'Q3_K_M', 'Q3_K_S', 'Q3_K_L', 'Q2_K', 'Q2_K_S',
  'IQ4_XS', 'IQ4_NL', 'IQ3_M', 'IQ3_S', 'IQ3_XS', 'IQ2_XS', 'IQ2_XXS',
  'MXFP4', 'NVFP4', 'Q4_0', 'Q4_1', 'Q5_0', 'Q5_1', 'F16', 'BF16', 'F32',
] as const;
const FALLBACK_KV_CACHES = [
  'f16', 'bf16', 'q8_0', 'q5_1', 'q5_0', 'q4_1', 'q4_0', 'iq4_nl', 'f32',
] as const;
const FRESH_BLUEZONE_PROMPT =
  'Improve Granite-4.0-H-Tiny Q4_K_M decode throughput on Bluezone with f16 KV and exact greedy parity.';

const PROMPT_PRESETS: Record<HardwareProfileId, {
  label: string;
  profile: HardwareProfileId;
  shape: string;
  deliveriesPerRun: number;
  prompt: string;
}> = {
  'bluezone-sm89': {
    label: 'Granite Hill-Climb (bluezone-sm89)',
    profile: 'bluezone-sm89',
    shape: 'auto',
    deliveriesPerRun: 32,
    prompt:
      'Accelerate Granite-4.0-H-Tiny (7B-A1B) useful decode throughput on bluezone-sm89 (2x RTX 4080 SUPER, 16,376 MiB VRAM/card) across Q4_K_M and Q2_K strata with Stage 1 & greedy parity gates.',
  },
  'spark-gb10': {
    label: 'MiMo IQ2_XS (spark-gb10)',
    profile: 'spark-gb10',
    shape: 'auto',
    deliveriesPerRun: 16,
    prompt:
      'Optimize MiMo (>200B MoE) decode throughput and Client TTFT on spark-gb10 (DGX Spark GB10, 108 GiB cgroup cap) with paired baseline vs candidate verification.',
  },
};

export function CdrWaveIntakeCard({
  cdrWaves,
  continuousRuns,
  defaultProfile = 'bluezone-sm89',
  initialParentWinner = '',
  initialContinuousMode = true,
}: CdrWaveIntakeCardProps) {
  const initialPreset = PROMPT_PRESETS[defaultProfile];
  const [prompt, setPrompt] = useState(initialPreset.prompt);
  const [promptEdited, setPromptEdited] = useState(false);
  const [targetProfile, setTargetProfile] = useState<HardwareProfileId>(defaultProfile);
  const [dimensionShape, setDimensionShape] = useState<string>('auto');
  const [selectedParentWinner, setParentWinner] = useState(initialParentWinner);

  // Issue #258: Continuous Run (N Iterations) controls
  const [continuousMode, setContinuousMode] = useState<boolean>(initialContinuousMode);
  const [iterationsK, setIterationsK] = useState<number>(8);
  const [iterationsDraft, setIterationsDraft] = useState<string>('8');
  const [deliveriesPerRun, setDeliveriesPerRun] = useState(initialPreset.deliveriesPerRun);
  const [deliveriesDraft, setDeliveriesDraft] = useState<string>(String(initialPreset.deliveriesPerRun));
  const [carryOverBest, setCarryOverBest] = useState<boolean>(true);
  const [weightQuant, setWeightQuant] = useState<string>('auto');
  const [kvCache, setKvCache] = useState<string>('auto');
  const [modelCatalog, setModelCatalog] = useState<CockpitModelCatalogPayload | null>(null);
  const [preflight, setPreflight] = useState<CockpitPreflightPayload | null>(null);
  const [selectedModelId, setSelectedModelId] = useState<string>('');
  const [selectedPackId, setSelectedPackId] = useState<string>('');
  const [showRegisterModel, setShowRegisterModel] = useState<boolean>(false);
  const [regSourceMode, setRegSourceMode] = useState<'gguf' | 'hf'>('gguf');
  const [regLocalPath, setRegLocalPath] = useState<string>('');
  const [regHfRepo, setRegHfRepo] = useState<string>('');
  const [regLabel, setRegLabel] = useState<string>('');
  const [regQuant, setRegQuant] = useState<string>('');
  const [regSubmitting, setRegSubmitting] = useState<boolean>(false);
  const [regMessage, setRegMessage] = useState<{ tone: 'idle' | 'ok' | 'err'; text: string }>({ tone: 'idle', text: '' });
  const [profileTier, setProfileTier] = useState<'off' | 'tier3a' | 'auto' | 'tier3b'>('off');
  const [finalists, setFinalists] = useState<1 | 3>(1);
  const profiling = useMemo(
    () => (targetProfile === 'bluezone-sm89' && profileTier !== 'off'
      ? { profile_tier: profileTier, finalists }
      : undefined),
    [finalists, profileTier, targetProfile],
  );
  const [localCampaign, setLocalCampaign] = useState<ContinuousRunCampaign | null>(null);
  const [stopping, setStopping] = useState<boolean>(false);
  const [submitting, setSubmitting] = useState(false);

  const [submitState, setSubmitState] = useState<{ tone: 'idle' | 'ok' | 'info' | 'err'; message: string }>({
    tone: 'idle',
    message: '',
  });

  useEffect(() => {
    setParentWinner(initialParentWinner);
  }, [initialParentWinner]);

  useEffect(() => {
    setIterationsDraft(String(iterationsK));
  }, [iterationsK]);

  useEffect(() => {
    setDeliveriesDraft(String(deliveriesPerRun));
  }, [deliveriesPerRun]);

  useEffect(() => {
    const ctrl = new AbortController();
    cockpitApi
      .getModels(ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) {
          setModelCatalog(data);
        }
      })
      .catch(() => {
        // Offline/test environments without /models gracefully fall back to built-in profiles
      });
    cockpitApi
      .fetchCockpitPreflight(ctrl.signal)
      .then((data) => {
        if (!ctrl.signal.aborted) {
          setPreflight(data);
        }
      })
      .catch(() => {
        // Legacy/offline mocks without /preflight simply omit the preflight banner
      });
    return () => ctrl.abort();
  }, []);

  const availableQuants = useMemo(() => {
    const ordered: string[] = [];
    const seen = new Set<string>();
    const push = (raw?: string | null) => {
      const val = (raw ?? '').trim().toUpperCase();
      if (!val || val === 'AUTO' || val === 'UNSPECIFIED' || seen.has(val)) return;
      seen.add(val);
      ordered.push(val);
    };
    for (const q of modelCatalog?.supported_quants ?? []) push(q);
    for (const m of modelCatalog?.models ?? []) {
      for (const p of m.packs ?? []) push(p.quant);
    }
    if (ordered.length === 0) {
      for (const q of FALLBACK_WEIGHT_QUANTS) push(q);
    }
    return ordered;
  }, [modelCatalog]);

  const availableKvCaches = useMemo(() => {
    const ordered: string[] = [];
    const seen = new Set<string>();
    const push = (raw?: string | null) => {
      const val = (raw ?? '').trim().toLowerCase();
      if (!val || val === 'auto' || seen.has(val)) return;
      seen.add(val);
      ordered.push(val);
    };
    for (const kv of modelCatalog?.supported_kv_caches ?? []) push(kv);
    if (ordered.length === 0) {
      for (const kv of FALLBACK_KV_CACHES) push(kv);
    }
    return ordered;
  }, [modelCatalog]);

  const catalogTargets = useMemo(() => {
    const builtIn = [
      { target_profile: 'bluezone-sm89', label: 'bluezone-sm89 (2× RTX 4080 SUPER · 16 GiB/card)' },
      { target_profile: 'spark-gb10', label: 'spark-gb10 (DGX Spark GB10 · 108 GiB unified)' },
    ];
    if (!modelCatalog?.targets?.length) return builtIn;
    const seen = new Set(builtIn.map((t) => t.target_profile));
    const merged = [...builtIn];
    for (const t of modelCatalog.targets) {
      if (!seen.has(t.target_profile)) {
        seen.add(t.target_profile);
        merged.push({ target_profile: t.target_profile, label: `${t.target_profile} (${t.label})` });
      }
    }
    return merged;
  }, [modelCatalog]);

  const compatibleModels = useMemo(() => {
    const all = modelCatalog?.models ?? [];
    if (all.length === 0) return [];
    const matching = all.filter(
      (m) => !(m.compatible_targets?.length) || m.compatible_targets.includes(targetProfile),
    );
    return sortModelsForTargetProfile(matching.length > 0 ? matching : all, targetProfile);
  }, [modelCatalog, targetProfile]);

  const activeModel = useMemo(() => {
    if (compatibleModels.length === 0) return null;
    if (selectedModelId) {
      const hit = compatibleModels.find((m) => m.model_id === selectedModelId);
      if (hit) return hit;
    }
    return compatibleModels[0];
  }, [compatibleModels, selectedModelId]);

  const activePacks = useMemo(() => {
    if (!activeModel) return [];
    const packs = activeModel.packs ?? [];
    const scoped = packs.filter(
      (p) => !(p.compatible_targets?.length) || p.compatible_targets.includes(targetProfile),
    );
    return scoped.length > 0 ? scoped : packs;
  }, [activeModel, targetProfile]);

  const activePack = useMemo(() => {
    if (activePacks.length === 0) return null;
    if (weightQuant !== 'auto') {
      const quantMatch = activePacks.find(
        (p) => p.quant.toUpperCase() === weightQuant.toUpperCase() && p.staged_locally,
      ) ?? activePacks.find((p) => p.quant.toUpperCase() === weightQuant.toUpperCase());
      if (quantMatch) return quantMatch;
    }
    if (selectedPackId) {
      const hit = activePacks.find((p) => p.pack_id === selectedPackId);
      if (hit) return hit;
    }
    return activePacks.find((p) => p.staged_locally) ?? activePacks[0];
  }, [activePacks, selectedPackId, weightQuant]);

  const handleSelectModel = (newModelId: string) => {
    setSelectedModelId(newModelId);
    const chosen = compatibleModels.find((m) => m.model_id === newModelId);
    if (chosen) {
      const preferred = chosen.packs.find((p) => p.staged_locally) ?? chosen.packs[0];
      setSelectedPackId(preferred?.pack_id ?? '');
    }
  };

  const handleRegisterModel = async () => {
    setRegSubmitting(true);
    setRegMessage({ tone: 'idle', text: '' });
    try {
      const res = await cockpitApi.registerModel({
        ...(regSourceMode === 'gguf' ? { local_path: regLocalPath.trim() } : { hf_repo: regHfRepo.trim() }),
        ...(regLabel.trim() ? { label: regLabel.trim() } : {}),
        ...(regQuant.trim() ? { quant: regQuant.trim() } : {}),
        compatible_targets: [targetProfile],
      });
      if (!res.ok) {
        setRegMessage({ tone: 'err', text: res.detail || `Registration failed (HTTP ${res.status})` });
        return;
      }
      if (res.catalog) {
        setModelCatalog(res.catalog);
      }
      const registeredId = res.entry?.model_id;
      const registeredPack = res.entry?.pack_id;
      if (registeredId) setSelectedModelId(registeredId);
      if (registeredPack) setSelectedPackId(registeredPack);
      const insp = res.entry?.gguf_inspection;
      const inspNote = insp
        ? ` · GGUF ${insp.architecture ?? (insp.is_moe ? 'MoE' : 'dense')}, ${insp.size_gb ?? '?'} GB${insp.groups ? ` (${insp.groups.routed_moe_experts} MoE / ${insp.groups.sensitive_core} core tensors)` : ''}`
        : '';
      setRegMessage({
        tone: 'ok',
        text: `Registered ${res.entry?.label ?? registeredId}${inspNote}`,
      });
      setRegLocalPath('');
      setRegHfRepo('');
      setRegLabel('');
      setRegQuant('');
    } catch (err) {
      setRegMessage({ tone: 'err', text: err instanceof Error ? err.message : String(err) });
    } finally {
      setRegSubmitting(false);
    }
  };

  const activeCampaign: ContinuousRunCampaign | null = useMemo(() => {
    const serverCampaigns = continuousRuns?.campaigns ?? [];
    const serverActive = serverCampaigns.find((campaign) => campaign.campaign_id === continuousRuns?.active_campaign_id);
    const serverLatest = serverActive ?? serverCampaigns[0];
    // A submit or stop acknowledgement can arrive before the next telemetry snapshot.
    if (localCampaign && (!serverLatest || localCampaign.updated_at > serverLatest.updated_at)) {
      return localCampaign;
    }
    return serverLatest ?? null;
  }, [continuousRuns, localCampaign]);

  const parentOptions = useMemo(() => {
    const opts: Array<{ value: string; label: string }> = [
      { value: '', label: 'None (start Iteration 1 from GPU stock baseline)' },
    ];
    const seen = new Set<string>(['']);
    const prof = HARDWARE_MODEL_PROFILES[targetProfile] ?? HARDWARE_MODEL_PROFILES['bluezone-sm89'];
    const activeModelHint = (activeModel?.label ?? activeModel?.model_id ?? '').toLowerCase();
    const matchesTargetOrModel = (row: { target_profile?: string; model?: string }) => {
      if (matchesBenchmarkScope(row, prof)) return true;
      const rowTarget = (row.target_profile ?? '').trim().toLowerCase();
      // Never leak a wave explicitly bound to a different hardware target
      if (rowTarget && rowTarget !== 'unknown' && rowTarget !== targetProfile.toLowerCase()) {
        return false;
      }
      if (rowTarget === targetProfile.toLowerCase()) return true;
      const rowModel = (row.model ?? '').trim().toLowerCase();
      if (rowModel && rowModel !== 'unknown') {
        if (activeModelHint && (activeModelHint.includes(rowModel) || rowModel.includes(activeModelHint.split(' ').pop() || ''))) {
          return true;
        }
        if (targetProfile === 'bluezone-sm89' && (rowModel.includes('granite') || rowModel.includes('lfm2.5'))) {
          return true;
        }
        if (targetProfile === 'spark-gb10' && rowModel.includes('mimo')) {
          return true;
        }
      }
      return false;
    };

    for (const step of cdrWaves?.carryover_progression ?? []) {
      if (!step.best_candidate_id || !matchesTargetOrModel(step)) continue;
      const val = `${step.wave_id}:${step.best_candidate_id}`;
      if (seen.has(val)) continue;
      seen.add(val);
      opts.push({
        value: val,
        label: `${step.label} → ${step.best_candidate_id} (${step.best_decode_tok_s.toFixed(1)} tok/s${
          step.best_speedup_x ? ` · ${step.best_speedup_x.toFixed(3)}×` : ''
        })`,
      });
    }
    // Also surface certified wave winners even if carryover_progression was empty
    for (const wave of cdrWaves?.waves ?? []) {
      if (!wave.best_candidate_id || wave.best_decode_tok_s == null || !matchesTargetOrModel(wave)) continue;
      const val = `${wave.wave_id}:${wave.best_candidate_id}`;
      if (seen.has(val)) continue;
      seen.add(val);
      opts.push({
        value: val,
        label: `${wave.label || wave.wave_id} → ${wave.best_candidate_id} (${wave.best_decode_tok_s.toFixed(1)} tok/s${
          wave.best_speedup_x ? ` · ${wave.best_speedup_x.toFixed(3)}×` : ''
        })`,
      });
    }
    return opts;
  }, [activeModel?.label, activeModel?.model_id, cdrWaves?.carryover_progression, cdrWaves?.waves, targetProfile]);
  const parentWinner = parentOptions.some((option) => option.value === selectedParentWinner)
    ? selectedParentWinner
    : '';

  const isAutoShape = useMemo(() => {
    const trimmed = dimensionShape.trim().toLowerCase();
    return trimmed === '' || trimmed === 'auto';
  }, [dimensionShape]);

  const overrideConflicts = useMemo(() => {
    const warnings: string[] = [];
    const text = prompt.toLowerCase();
    if (weightQuant !== 'auto') {
      const mentionedQuants = availableQuants.filter((q) =>
        new RegExp(`\\b${q.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`, 'i').test(text),
      );
      if (mentionedQuants.length === 1 && mentionedQuants[0].toUpperCase() !== weightQuant.toUpperCase()) {
        warnings.push(
          `Prompt mentions ${mentionedQuants[0]}, but Advanced Quantization Lock is set to ${weightQuant}.`,
        );
      }
    }
    if (kvCache !== 'auto') {
      const mentionedKv = availableKvCaches.filter((kv) =>
        new RegExp(`\\b${kv.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}\\b`, 'i').test(prompt),
      );
      if (mentionedKv.length === 1 && mentionedKv[0].toLowerCase() !== kvCache.toLowerCase()) {
        warnings.push(
          `Prompt mentions ${mentionedKv[0]} KV, but Advanced KV Cache Precision is set to ${kvCache}.`,
        );
      }
    }
    return warnings;
  }, [availableKvCaches, availableQuants, kvCache, prompt, weightQuant]);

  const activeAdvancedCount = useMemo(() => {
    let count = 0;
    if (weightQuant !== 'auto') count += 1;
    if (kvCache !== 'auto') count += 1;
    if (parentWinner) count += 1;
    if (profileTier !== 'off') count += 1;
    if (!isAutoShape) count += 1;
    return count;
  }, [isAutoShape, kvCache, parentWinner, profileTier, weightQuant]);

  const applyPreset = (profile: HardwareProfileId) => {
    const preset = PROMPT_PRESETS[profile];
    if (profile !== targetProfile) setParentWinner('');
    setTargetProfile(profile);
    setPrompt(preset.prompt);
    setPromptEdited(false);
    setDimensionShape(preset.shape);
    setDeliveriesPerRun(preset.deliveriesPerRun);
  };

  const shapeSummary = useMemo(() => {
    if (isAutoShape) return null;
    const m = dimensionShape.trim().match(/^(\d+)\s*[x×]\s*(\d+)\s*[x×]\s*(\d+)$/i);
    if (!m) return null;
    const c = Number(m[1]);
    const d = Number(m[2]);
    const r = Number(m[3]);
    if (c > 0 && d > 0 && r > 0) {
      return { C: c, D: d, R: r, total: c * d * r };
    }
    return null;
  }, [dimensionShape, isAutoShape]);

  const schedulePreview = useMemo(
    () =>
      buildContinuousRunSchedule({
        iterationsK,
        deliveriesPerRun,
        carryOverBest,
        initialParentWinner: parentWinner || null,
      }),
    [carryOverBest, deliveriesPerRun, iterationsK, parentWinner],
  );

  const intentPayload = useMemo(() => {
    const prof = HARDWARE_MODEL_PROFILES[targetProfile] ?? HARDWARE_MODEL_PROFILES['bluezone-sm89'];
    const resolvedShape = isAutoShape
      ? 'auto'
      : shapeSummary
        ? { C: shapeSummary.C, D: shapeSummary.D, R: shapeSummary.R }
        : dimensionShape.trim();
    const base = {
      schema: continuousMode ? 'factory.continuous-run-intent/1' : 'factory.cdr-wave-intent/1',
      objective: prompt.trim(),
      target_profile: targetProfile,
      model: activeModel?.label ?? prof.model,
      ...(selectedModelId ? { model_id: selectedModelId } : activeModel ? { model_id: activeModel.model_id } : {}),
      ...(activePack ? { pack_id: activePack.pack_id } : {}),
      dimension_shape: resolvedShape,
      hardware_guard: {
        memory_kind: prof.memoryKind,
        memory_cap: `${prof.memoryCapValue} ${prof.memoryCapUnit}`,
        peak_bandwidth_gbs: prof.peakBandwidthGBs,
      },
    };
    if (!continuousMode) {
      return {
        ...base,
        parent_winner: parentWinner || null,
      };
    }
    return {
      ...base,
      continuous_run: {
        iterations_k: iterationsK,
        deliveries_per_run: deliveriesPerRun,
        total_deliveries_budget: iterationsK * deliveriesPerRun,
        ...profiling,
        carry_over_best: carryOverBest,
        ...(weightQuant !== 'auto' ? { weight_quant: weightQuant } : {}),
        ...(kvCache !== 'auto' ? { kv_cache: kvCache } : {}),
        iteration_1_parent_winner: parentWinner || null,
        iterations_2_to_k_parent_winner: carryOverBest ? 'latest' : parentWinner || null,
      },
    };
  }, [activeModel, activePack, carryOverBest, continuousMode, deliveriesPerRun, dimensionShape, isAutoShape, iterationsK, kvCache, parentWinner, profiling, prompt, selectedModelId, shapeSummary, targetProfile, weightQuant]);

  const handleCopyJson = async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(intentPayload, null, 2));
      setSubmitState({
        tone: 'ok',
        message: continuousMode
          ? `Copied ${iterationsK}-iteration continuous_run.json (${iterationsK}×${deliveriesPerRun} deliveries) to clipboard.`
          : 'Copied declarative C×D×R intent.json to clipboard.',
      });
    } catch {
      setSubmitState({ tone: 'info', message: 'Clipboard unavailable. Expand Run request JSON to copy it manually.' });
    }
  };

  const handleSubmitSingleWave = async () => {
    if (isTailnetCockpit()) {
      if (!isAutoShape && (!shapeSummary || shapeSummary.total > 4096)) {
        setSubmitState({ tone: 'err', message: 'Enter a C×D×R shape with 1 to 4096 deliveries.' });
        return;
      }
      const singleDeliveries = isAutoShape
        ? Math.max(1, Math.min(4096, Math.round(deliveriesPerRun || 32)))
        : shapeSummary!.total;
      await startCockpitRun(1, singleDeliveries, false);
      return;
    }
    if (!prompt.trim()) {
      setSubmitState({ tone: 'err', message: 'Enter a plain-English optimization prompt first.' });
      return;
    }
    if (!isAutoShape && (!shapeSummary || shapeSummary.total > 4096)) {
      setSubmitState({ tone: 'err', message: 'Enter a C×D×R shape with 1 to 4096 deliveries (or "auto").' });
      return;
    }
    setSubmitState({ tone: 'info', message: 'Submitting declarative C×D×R wave intent to Studio...' });
    try {
      const requestBody: Record<string, unknown> = {
        text: prompt.trim(),
        target: intentPayload.target_profile,
        dimension_shape: isAutoShape ? 'auto' : intentPayload.dimension_shape,
      };
      const resp = await fetch(`${getApiBase()}/api/factory/intent/runs`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(requestBody),
      });
      if (resp.status === 403) {
        setSubmitState({
          tone: 'info',
          message:
            'This Cockpit is read-only. Use Copy run request to export your request for Studio or the CLI.',
        });
        return;
      }
      if (!resp.ok) {
        let errDetail = '';
        try {
          const errJson = (await resp.json()) as { detail?: string | { message?: string; code?: string }; error?: string };
          errDetail =
            typeof errJson.detail === 'string'
              ? errJson.detail
              : errJson.detail?.message || errJson.detail?.code || errJson.error || '';
        } catch {
          errDetail = (await resp.text().catch(() => '')).slice(0, 180);
        }
        setSubmitState({
          tone: 'err',
          message: errDetail ? `Studio returned HTTP ${resp.status}: ${errDetail}` : `Studio returned HTTP ${resp.status}.`,
        });
        return;
      }
      const data = (await resp.json()) as { id?: string; intent_id?: string };
      setSubmitState({
        tone: 'ok',
        message: `Wave intent accepted by Studio (${data.id ?? data.intent_id ?? 'queued'}).`,
      });
    } catch (err) {
      setSubmitState({
        tone: 'info',
        message: `Direct POST unavailable (${err instanceof Error ? err.message : String(err)}). Use Copy run request to export your request.`,
      });
    }
  };

  const freshBluezoneAvailable = targetProfile === 'bluezone-sm89'
    && Boolean(document.querySelector('meta[name="jiuwen-cockpit-fresh-bluezone"]'));

  const [freshShape, setFreshShape] = useState<'4x1x4' | '2x1x1'>('4x1x4');
  const freshMatrix = freshShape === '2x1x1' ? { C: 2, D: 1, R: 1 } : { C: 4, D: 1, R: 4 };

  const startCockpitRun = async (iterations: number, deliveries: number, carryOver: boolean, freshBluezone = false) => {
    if (!prompt.trim()) {
      setSubmitState({ tone: 'err', message: 'Enter a plain-English optimization prompt first.' });
      return;
    }
    setSubmitting(true);
    setSubmitState({
      tone: 'info',
      message: `Submitting ${iterations} × ${deliveries} deliveries to Cockpit...`,
    });
    try {
      const selectedPrompt = freshBluezone && prompt === PROMPT_PRESETS['bluezone-sm89'].prompt
        ? FRESH_BLUEZONE_PROMPT
        : prompt.trim();
      const res = await cockpitApi.startContinuousRun(
        {
          prompt: selectedPrompt,
          target_profile: targetProfile,
          iterations_k: iterations,
          deliveries_per_run: deliveries,
          ...(freshBluezone
            ? { weight_quant: 'Q4_K_M' as const, kv_cache: 'f16' as const }
            : {
                ...profiling,
                ...(weightQuant !== 'auto' ? { weight_quant: weightQuant } : {}),
                ...(kvCache !== 'auto' ? { kv_cache: kvCache } : {}),
                ...(selectedModelId ? { model_id: selectedModelId } : {}),
                ...(selectedPackId ? { pack_id: selectedPackId } : {}),
              }),
          dimension_shape: freshBluezone ? freshMatrix : intentPayload.dimension_shape,
          carry_over_best: carryOver,
          initial_parent_winner: freshBluezone ? null : parentWinner || null,
        },
        freshBluezone,
      );
      if (res.ok && res.campaign) {
        setLocalCampaign(res.campaign);
        setSubmitState({
          tone: 'ok',
          message: `Continuous Run ${res.campaign.campaign_id} started: Iteration ${res.campaign.current_iteration} / ${res.campaign.iterations_k} (${res.campaign.status}).`,
        });
        return;
      }
      if (res.status === 401 || res.status === 403) {
        const readOnly = res.status === 403 && /read.only|disabled/i.test(res.detail ?? '');
        setSubmitState({
          tone: 'info',
          message: readOnly
            ? 'This Cockpit is read-only. Use Copy run request to export your request.'
            : 'You need operator access to start a run. Open the operator Cockpit and sign in, then try again.',
        });
        return;
      }
      if (res.status === 400 && res.detail === 'planner_java_unavailable') {
        setSubmitState({
          tone: 'err',
          message: 'Run blocked. On the worker, set FACTORY_JAVA to a Java 11+ executable or add Java 11+ to PATH.',
        });
        return;
      }
      if (res.status === 400 && res.detail === 'planner_tlc_unavailable') {
        setSubmitState({
          tone: 'err',
          message:
            'TLC failed. Set FACTORY_TLA2TOOLS to the full path of tla2tools.jar and check worker temp permissions.',
        });
        return;
      }
      if (res.status === 400 && /already running/i.test(res.detail ?? '')) {
        setSubmitState({ tone: 'err', message: 'A run is already active. Wait for it to finish, then try again.' });
        return;
      }
      if (/TURN_FAILED|18768|quota|credit/i.test(`${res.detail ?? ''} ${res.message ?? ''}`)) {
        setSubmitState({
          tone: 'err',
          message:
            'Model bridge (:18768) reported provider_error:TURN_FAILED / workspace quota depletion. Replenish credits or switch the active route in studio-route.env before retrying.',
        });
        return;
      }
      setSubmitState({
        tone: 'err',
        message:
          res.message || res.detail
            ? String(res.message || res.detail).slice(0, 260)
            : 'The Cockpit could not start your run. Check preflight setup and run status before trying again.',
      });
    } catch {
      setSubmitState({
        tone: 'err',
        message: 'The Cockpit could not confirm your run. Refresh the run status before trying again.',
      });
    } finally {
      setSubmitting(false);
    }
  };

  const handleStartContinuousRun = async () => {
    const iterations = Math.max(1, Math.min(20, Math.round(iterationsK || 8)));
    const deliveries = Math.max(1, Math.min(4096, Math.round(deliveriesPerRun || 32)));
    setIterationsK(iterations);
    setDeliveriesPerRun(deliveries);
    await startCockpitRun(iterations, deliveries, carryOverBest);
  };

  const handleStopAfterCurrent = async () => {
    if (!activeCampaign) return;
    setStopping(true);
    try {
      const res = await cockpitApi.stopContinuousRunAfterCurrent(activeCampaign.campaign_id);
      if (res.ok && res.campaign) {
        setLocalCampaign(res.campaign);
        setSubmitState({
          tone: 'info',
          message: `Graceful halt armed — Iteration ${res.campaign.current_iteration} will finish cleanly; Iteration ${res.campaign.current_iteration + 1} will not be scheduled.`,
        });
      } else {
        setSubmitState({ tone: 'err', message: res.detail || `Stop request returned HTTP ${res.status}` });
      }
    } catch (err) {
      setSubmitState({ tone: 'err', message: err instanceof Error ? err.message : String(err) });
    } finally {
      setStopping(false);
    }
  };

  const isRunningCampaign = Boolean(
    activeCampaign && (activeCampaign.status === 'running' || activeCampaign.status === 'stopping_after_current'),
  );

  return (
    <div className="ck-card" style={{ borderTop: '3px solid #2563eb' }} data-testid="cdr-wave-intake-card">
      <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 8 }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span>Simple Prompt · C × D × R Wave &amp; Continuous Run Launcher</span>
          <div style={{ display: 'inline-flex', gap: 4, background: '#f1f5f9', padding: 2, borderRadius: 7 }}>
            <button
              type="button"
              className={`ck-sub-btn ${!continuousMode ? 'on-l1' : ''}`}
              style={{ padding: '2px 8px', fontSize: 10.2 }}
              onClick={() => setContinuousMode(false)}
              data-testid="intake-mode-single"
            >
              Single Wave
            </button>
            <button
              type="button"
              className={`ck-sub-btn ${continuousMode ? 'on-l2' : ''}`}
              style={{ padding: '2px 8px', fontSize: 10.2 }}
              onClick={() => setContinuousMode(true)}
              data-testid="intake-mode-continuous"
            >
              <Repeat size={10} style={{ marginRight: 3, verticalAlign: '-1px' }} aria-hidden />
              Continuous Run ({iterationsK}×)
            </button>
          </div>
          {continuousMode ? (
            <span className="ck-pill ck-pill-l2 ck-mono" style={{ fontSize: 9.8 }}>
              {iterationsK} iters × {deliveriesPerRun} deliv = {iterationsK * deliveriesPerRun} total
            </span>
          ) : (
            shapeSummary && (
              <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 9.8 }}>
                {shapeSummary.C}C × {shapeSummary.D}D × {shapeSummary.R}R = {shapeSummary.total} combos
              </span>
            )
          )}
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          {Object.values(PROMPT_PRESETS).map((preset) => (
            <button
              key={preset.label}
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ padding: '3px 9px', fontSize: 10.5 }}
              onClick={() => applyPreset(preset.profile)}
              data-testid={`factory-runs-wave-intake-preset-${preset.profile}`}
            >
              Preset: {preset.label}
            </button>
          ))}
        </div>
      </div>

      {/* #473 Fresh-Laptop Preflight Actionable Banner */}
      {preflight && !preflight.ok && preflight.remediations.length > 0 && (
        <div
          role="alert"
          data-testid="cockpit-preflight-banner"
          style={{
            marginBottom: 10,
            padding: '10px 12px',
            borderRadius: 8,
            border: '1px solid #f59e0b',
            background: '#fffbeb',
            color: '#92400e',
            fontSize: 11.4,
            display: 'flex',
            flexDirection: 'column',
            gap: 6,
          }}
        >
          <div style={{ fontWeight: 800 }}>
            Environment setup required ({preflight.remediations.length}): {preflight.summary}
          </div>
          {preflight.remediations.map((rem) => (
            <div key={rem.id} style={{ fontSize: 11, lineHeight: 1.4 }} data-testid={`preflight-remediation-${rem.id}`}>
              <strong>{rem.title}:</strong> {rem.message} — <span>{rem.action}</span>
            </div>
          ))}
        </div>
      )}

      {/* Live Continuous Run Progress Banner + Graceful Stop After Current Run */}
      {continuousRuns?.blocker && (
        <div
          role="alert"
          data-testid="factory-runs-launch-blocker"
          style={{
            marginBottom: 10,
            padding: '9px 12px',
            borderRadius: 8,
            border: '1px solid #fcd34d',
            background: '#fffbeb',
            color: '#92400e',
            fontSize: 11.5,
            fontWeight: 600,
          }}
        >
          Launch prerequisite required: {continuousRuns.blocker.message}
        </div>
      )}

      {activeCampaign?.bridge_diagnostic && (
        <div
          role="alert"
          data-testid="model-bridge-quota-banner"
          style={{
            marginBottom: 12,
            padding: '10px 12px',
            borderRadius: 9,
            border: '1px solid #fca5a5',
            background: '#fef2f2',
            color: '#991b1b',
            display: 'flex',
            flexDirection: 'column',
            gap: 4,
          }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 6 }}>
            <strong style={{ fontSize: 12 }}>
              Model Bridge Alert ({activeCampaign.bridge_diagnostic.endpoint}) ·{' '}
              {activeCampaign.bridge_diagnostic.code === 'model_bridge_quota_depleted'
                ? 'Workspace Credits / Quota Depleted'
                : 'Repeated Provider Turn Failures'}
            </strong>
            <span className="ck-pill ck-pill-amber ck-mono" style={{ fontSize: 9.8 }}>
              {activeCampaign.bridge_diagnostic.failure_count}× TURN_FAILED
            </span>
          </div>
          <div style={{ fontSize: 11.5 }}>{activeCampaign.bridge_diagnostic.summary}</div>
          <div style={{ fontSize: 11, color: '#7f1d1d' }}>
            <strong>Next step:</strong> {activeCampaign.bridge_diagnostic.guidance}
          </div>
        </div>
      )}

      {activeCampaign && (
        <div
          style={{
            marginBottom: 12,
            padding: '10px 12px',
            borderRadius: 9,
            border: `1px solid ${
              activeCampaign.status === 'running'
                ? '#bfdbfe'
                : activeCampaign.status === 'stopping_after_current'
                  ? '#fde68a'
                  : activeCampaign.status === 'completed'
                    ? '#a7f3d0'
                    : '#e2e8f0'
            }`,
            background:
              activeCampaign.status === 'running'
                ? '#eff6ff'
                : activeCampaign.status === 'stopping_after_current'
                  ? '#fffbeb'
                  : activeCampaign.status === 'completed'
                    ? '#ecfdf5'
                    : '#f8fafc',
          }}
          data-testid="continuous-run-progress-banner"
        >
          <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 8 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
              <span style={{ fontWeight: 800, fontSize: 12, color: '#0f172a' }}>
                {formatHumanCampaignLabel(activeCampaign)} ·{' '}
                {activeCampaign.status === 'running'
                  ? activeCampaign.phase ?? 'Running'
                  : activeCampaign.status === 'stopping_after_current'
                    ? 'Stopping after current run'
                    : activeCampaign.status === 'stopped_gracefully'
                      ? 'Stopped gracefully'
                      : activeCampaign.status === 'completed'
                        ? 'Completed'
                        : activeCampaign.status}
              </span>
              <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 9.6, display: 'inline-flex', alignItems: 'center', gap: 5, flexWrap: 'wrap' }}>
                <CopyableIdBadge value={activeCampaign.campaign_id} maxChars={24} testId="factory-runs-campaign-id" />
                <span>
                  {activeCampaign.target_profile} · {activeCampaign.deliveries_per_run} deliv/run
                  {activeCampaign.weight_quant ? ` · ${activeCampaign.weight_quant}` : ''}
                  {activeCampaign.kv_cache ? ` · ${activeCampaign.kv_cache} KV` : ''}
                </span>
                {activeCampaign.report_sha256 && (
                  <CopyableIdBadge value={activeCampaign.report_sha256} prefix="sha256" maxChars={16} testId="factory-runs-lab-report-sha256" />
                )}
              </span>
              {activeCampaign.error && (
                <div
                  role="alert"
                  style={{
                    fontSize: 10.8,
                    color: '#991b1b',
                    background: '#fef2f2',
                    border: '1px solid #fecaca',
                    borderRadius: 6,
                    padding: '5px 8px',
                    width: '100%',
                  }}
                >
                  <div className="ck-mono" style={{ fontWeight: 700 }}>{activeCampaign.error}</div>
                  {(() => {
                    const lastAttempt = activeCampaign.wave_attempts?.[activeCampaign.wave_attempts.length - 1];
                    const hint = describeWaveErrorRemediation({
                      stage: lastAttempt?.stage,
                      errorId: lastAttempt?.error_id,
                      reason: activeCampaign.error,
                      exitCode: lastAttempt?.exit_code,
                    });
                    return hint ? <div style={{ color: '#92400e', marginTop: 3 }}>{hint}</div> : null;
                  })()}
                </div>
              )}
            </div>
            {isRunningCampaign && !activeCampaign.observed && (
              <button
                type="button"
                className="ck-btn"
                disabled={stopping || activeCampaign.stop_after_current}
                onClick={() => void handleStopAfterCurrent()}
                style={{
                  padding: '4px 10px',
                  fontSize: 10.6,
                  background: activeCampaign.stop_after_current ? '#fef3c7' : '#fee2e2',
                  color: activeCampaign.stop_after_current ? '#92400e' : '#b91c1c',
                  border: `1px solid ${activeCampaign.stop_after_current ? '#fcd34d' : '#fca5a5'}`,
                }}
                data-testid="continuous-run-stop-after-current"
              >
                <Square size={10} aria-hidden />
                <span>
                  {activeCampaign.stop_after_current
                    ? `Draining Iter ${activeCampaign.current_iteration}...`
                    : 'Stop After Current Run'}
                </span>
              </button>
            )}
          </div>
          {activeCampaign.batch_progress && (
            <div
              data-testid="continuous-run-batch-progress"
              style={{
                marginTop: 8,
                padding: '7px 10px',
                borderRadius: 7,
                background: '#ffffff',
                border: '1px solid #dbeafe',
                display: 'flex',
                flexWrap: 'wrap',
                gap: 8,
                alignItems: 'center',
                fontSize: 10.8,
              }}
            >
              <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 10 }}>
                Planning batch {activeCampaign.batch_progress.planning_batch_current}/{activeCampaign.batch_progress.planning_batch_total}
              </span>
              <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 10 }}>
                Active builders: {activeCampaign.batch_progress.active_parallel_builders} ({activeCampaign.batch_progress.build_completed}/{activeCampaign.batch_progress.build_total} built)
              </span>
              <span className="ck-pill ck-pill-l2 ck-mono" style={{ fontSize: 10 }}>
                Warm build cache hits: {activeCampaign.batch_progress.warm_build_cache_hits}
              </span>
              <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 10 }}>
                Lab Tier 1: {activeCampaign.batch_progress.tier1_completed}/{activeCampaign.batch_progress.tier1_total} · Tier 2: {activeCampaign.batch_progress.tier2_completed}/{activeCampaign.batch_progress.tier2_total}
              </span>
            </div>
          )}

          <div style={{ display: 'flex', gap: 4, flexWrap: 'wrap', marginTop: 8 }}>
            {(activeCampaign.iterations ?? []).map((it) => {
              const bg =
                it.status === 'completed'
                  ? '#d1fae5'
                  : it.status === 'running'
                    ? '#dbeafe'
                    : it.status === 'skipped'
                      ? '#fef3c7'
                      : it.status === 'failed'
                        ? '#fee2e2'
                        : '#f1f5f9';
              const col =
                it.status === 'completed'
                  ? '#065f46'
                  : it.status === 'running'
                    ? '#1d4ed8'
                    : it.status === 'skipped'
                      ? '#92400e'
                      : it.status === 'failed'
                        ? '#b91c1c'
                        : '#64748b';
              return (
                <span
                  key={it.iteration}
                  title={`Iter ${it.iteration}: ${it.status} · parent_winner=${it.parent_winner ?? 'baseline'}${it.note ? ` · ${it.note}` : ''}`}
                  className="ck-mono"
                  style={{
                    padding: '2px 7px',
                    borderRadius: 5,
                    fontSize: 9.6,
                    fontWeight: 700,
                    background: bg,
                    color: col,
                  }}
                >
                  #{it.iteration} {it.status === 'completed' ? '✓' : it.status === 'running' ? '●' : it.status === 'skipped' ? '⊘' : '○'}
                </span>
              );
            })}
          </div>
        </div>
      )}

      <div className="ck-grid-2" style={{ gap: 12, alignItems: 'start' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
            Plain-English Optimization Prompt
            <div style={{ fontSize: 10.3, fontWeight: 500, color: '#64748b', marginTop: 2 }} data-testid="cdr-prompt-scope-hint">
              Describe your goal or extra constraints (e.g., exact greedy parity, TTFT target). Hardware Target &amp; Model below are bound automatically — no need to repeat them in text.
            </div>
            <textarea
              rows={3}
              value={prompt}
              aria-label="Plain-English Optimization Prompt"
              onChange={(e) => {
                setPrompt(e.target.value);
                setPromptEdited(true);
              }}
              placeholder="Maximize decode throughput with exact greedy parity (no need to repeat target hardware or model)..."
              style={{
                width: '100%',
                marginTop: 4,
                padding: '8px 10px',
                borderRadius: 8,
                border: '1px solid #cbd5e1',
                fontSize: 11.5,
                fontFamily: 'inherit',
                resize: 'vertical',
              }}
              data-testid="factory-runs-wave-intake-prompt"
            />
          </label>

          {/* Minimal Non-Redundant Selectors: Hardware Target + Model (Issue #454 / #448) */}
          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8, alignItems: 'start' }} data-testid="cdr-dynamic-model-selector">
            <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
              Target Profile
              <select
                value={targetProfile}
                onChange={(e) => {
                  const next = e.target.value as HardwareProfileId;
                  setSelectedModelId('');
                  setSelectedPackId('');
                  if (next !== targetProfile) setParentWinner('');
                  setTargetProfile(next);
                  const isUneditedPreset =
                    !promptEdited &&
                    Object.values(PROMPT_PRESETS).some((preset) => preset.prompt === prompt);
                  if (next in PROMPT_PRESETS) {
                    const preset = PROMPT_PRESETS[next];
                    if (isUneditedPreset) {
                      setPrompt(preset.prompt);
                    }
                    setDeliveriesPerRun(preset.deliveriesPerRun);
                  }
                }}
                style={{
                  width: '100%',
                  marginTop: 4,
                  padding: '6px 8px',
                  borderRadius: 7,
                  border: '1px solid #cbd5e1',
                  fontSize: 11,
                }}
                data-testid="wave-intake-profile"
              >
                {catalogTargets.map((t) => (
                  <option key={t.target_profile} value={t.target_profile}>
                    {t.label}
                  </option>
                ))}
              </select>
            </label>

            <div style={{ display: 'flex', flexDirection: 'column', gap: 4 }}>
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 6 }}>
                <label htmlFor="cdr-model-select-input" style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
                  Model ({compatibleModels.length || 1})
                </label>
                <button
                  type="button"
                  className="ck-sub-btn"
                  style={{ fontSize: 10, padding: '1px 7px' }}
                  onClick={() => setShowRegisterModel((v) => !v)}
                  data-testid="cdr-register-model-toggle"
                >
                  {showRegisterModel ? 'Close' : '+ Register GGUF / HF'}
                </button>
              </div>
              <select
                id="cdr-model-select-input"
                value={activeModel?.model_id ?? ''}
                onChange={(e) => handleSelectModel(e.target.value)}
                aria-label="Catalog Model"
                disabled={compatibleModels.length === 0}
                style={{
                  width: '100%',
                  padding: '6px 8px',
                  borderRadius: 7,
                  border: '1px solid #cbd5e1',
                  background: '#ffffff',
                  fontSize: 11,
                }}
                data-testid="cdr-model-select"
              >
                {compatibleModels.length === 0 ? (
                  <option value="">{HARDWARE_MODEL_PROFILES[targetProfile]?.model ?? 'Target default model'}</option>
                ) : (
                  compatibleModels.map((m) => (
                    <option key={m.model_id} value={m.model_id}>
                      {m.label} [{m.architecture}{m.vram_gb != null ? ` · ~${m.vram_gb} GiB` : ''}]
                    </option>
                  ))
                )}
              </select>
            </div>
          </div>

          {activeModel && (
            <div style={{ display: 'flex', flexWrap: 'wrap', gap: 6, alignItems: 'center' }} data-testid="cdr-model-meta-pills">
              <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 9.8 }}>
                arch: {activeModel.architecture}
              </span>
              {activeModel.vram_gb != null && (
                <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 9.8 }}>
                  VRAM: ~{activeModel.vram_gb} GiB
                </span>
              )}
              {activePack?.staged_locally && (
                <span className="ck-pill ck-pill-l2 ck-mono" style={{ fontSize: 9.8 }}>
                  GGUF Staged ({activePack.quant})
                </span>
              )}
              <span className="ck-pill ck-pill-muted ck-mono" style={{ fontSize: 9.8 }}>
                Quant / KV / Shape: {activeAdvancedCount === 0 ? 'Auto (Intent Compiler)' : `${activeAdvancedCount} Advanced override${activeAdvancedCount > 1 ? 's' : ''}`}
              </span>
            </div>
          )}

          {showRegisterModel && (
            <div
              style={{
                padding: '8px 10px',
                borderRadius: 8,
                border: '1px solid #cbd5e1',
                background: '#f8fafc',
                display: 'flex',
                flexDirection: 'column',
                gap: 6,
              }}
              data-testid="cdr-register-model-form"
            >
              <div style={{ display: 'flex', gap: 6, alignItems: 'center' }}>
                <button
                  type="button"
                  className={`ck-sub-btn ${regSourceMode === 'gguf' ? 'on-l1' : ''}`}
                  style={{ fontSize: 10.2, padding: '2px 8px' }}
                  onClick={() => setRegSourceMode('gguf')}
                >
                  Local GGUF Path
                </button>
                <button
                  type="button"
                  className={`ck-sub-btn ${regSourceMode === 'hf' ? 'on-l1' : ''}`}
                  style={{ fontSize: 10.2, padding: '2px 8px' }}
                  onClick={() => setRegSourceMode('hf')}
                >
                  Hugging Face Repo ID
                </button>
              </div>

              {regSourceMode === 'gguf' ? (
                <input
                  type="text"
                  value={regLocalPath}
                  onChange={(e) => setRegLocalPath(e.target.value)}
                  placeholder="/path/to/model.gguf (or C:\models\model.gguf)"
                  aria-label="Local GGUF Path"
                  className="ck-mono"
                  style={{ width: '100%', padding: '5px 8px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 10.8 }}
                  data-testid="cdr-register-local-path-input"
                />
              ) : (
                <input
                  type="text"
                  value={regHfRepo}
                  onChange={(e) => setRegHfRepo(e.target.value)}
                  placeholder="org/model-repo-GGUF"
                  aria-label="Hugging Face Repo ID"
                  className="ck-mono"
                  style={{ width: '100%', padding: '5px 8px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 10.8 }}
                  data-testid="cdr-register-hf-repo-input"
                />
              )}

              <div style={{ display: 'grid', gridTemplateColumns: '1fr 0.6fr auto', gap: 6, alignItems: 'center' }}>
                <input
                  type="text"
                  value={regLabel}
                  onChange={(e) => setRegLabel(e.target.value)}
                  placeholder="Display label (optional)"
                  aria-label="Model Display Label"
                  style={{ padding: '5px 8px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 10.8 }}
                  data-testid="cdr-register-label-input"
                />
                <input
                  type="text"
                  value={regQuant}
                  onChange={(e) => setRegQuant(e.target.value)}
                  placeholder="Quant (e.g. Q4_K_M)"
                  aria-label="Model Quant"
                  className="ck-mono"
                  style={{ padding: '5px 8px', borderRadius: 6, border: '1px solid #cbd5e1', fontSize: 10.8 }}
                  data-testid="cdr-register-quant-input"
                />
                <button
                  type="button"
                  className="ck-btn ck-btn-l2"
                  disabled={regSubmitting || (regSourceMode === 'gguf' ? !regLocalPath.trim() : !regHfRepo.trim())}
                  onClick={() => void handleRegisterModel()}
                  style={{ padding: '5px 10px', fontSize: 10.6 }}
                  data-testid="cdr-register-model-submit"
                >
                  {regSubmitting ? 'Inspecting…' : 'Inspect & Register'}
                </button>
              </div>

              {regMessage.text && (
                <div
                  className="ck-mono"
                  style={{
                    fontSize: 10.4,
                    color: regMessage.tone === 'err' ? '#b91c1c' : '#047857',
                  }}
                  data-testid="cdr-register-model-status"
                >
                  {regMessage.text}
                </div>
              )}
            </div>
          )}

          {/* Continuous Run Controls (Iterations K, Deliveries per run N, Carryover checkbox) */}
          {continuousMode && (
            <div
              style={{
                padding: '9px 11px',
                borderRadius: 8,
                border: '1px solid #a7f3d0',
                background: '#f0fdf4',
                display: 'flex',
                flexDirection: 'column',
                gap: 8,
              }}
              data-testid="continuous-run-controls"
            >
              <div style={{ display: 'grid', gridTemplateColumns: '1.15fr 0.85fr', gap: 8 }}>
                <label style={{ fontSize: 10.8, fontWeight: 750, color: '#065f46' }}>
                  Iterations (K · 1–20)
                  <div style={{ display: 'flex', gap: 4, marginTop: 4, alignItems: 'center' }}>
                    <input
                      type="text"
                      inputMode="numeric"
                      aria-label="Iterations (K)"
                      value={iterationsDraft}
                      onChange={(e) => {
                        const raw = e.target.value;
                        if (!/^\d*$/.test(raw)) return;
                        setIterationsDraft(raw);
                        if (raw !== '') {
                          const parsed = Number(raw);
                          if (Number.isInteger(parsed) && parsed >= 1 && parsed <= 20) {
                            setIterationsK(parsed);
                          }
                        }
                      }}
                      onBlur={() => {
                        const clamped = Math.max(1, Math.min(20, Number(iterationsDraft) || 1));
                        setIterationsK(clamped);
                        setIterationsDraft(String(clamped));
                      }}
                      style={{
                        width: 56,
                        padding: '4px 6px',
                        borderRadius: 6,
                        border: '1px solid #86efac',
                        fontSize: 11.2,
                        fontWeight: 700,
                        fontFamily: 'SF Mono,Menlo,monospace',
                      }}
                      data-testid="continuous-run-iterations-k"
                    />
                    {PRESET_ITERATIONS.map((k) => (
                      <button
                        key={k}
                        type="button"
                        className={`ck-sub-btn ${iterationsK === k ? 'on-l2' : ''}`}
                        style={{ padding: '3px 7px', fontSize: 10 }}
                        onClick={() => {
                          setIterationsK(k);
                          setIterationsDraft(String(k));
                        }}
                      >
                        K={k}
                      </button>
                    ))}
                  </div>
                </label>

                <label style={{ fontSize: 10.8, fontWeight: 750, color: '#065f46' }}>
                  Delivery Size per run (N)
                  <div style={{ display: 'flex', gap: 4, marginTop: 4, alignItems: 'center' }}>
                    <input
                      type="text"
                      inputMode="numeric"
                      aria-label="Deliveries per run (N)"
                      value={deliveriesDraft}
                      onChange={(e) => {
                        const raw = e.target.value;
                        if (!/^\d*$/.test(raw)) return;
                        setDeliveriesDraft(raw);
                        if (raw !== '') {
                          const parsed = Number(raw);
                          if (Number.isInteger(parsed) && parsed >= 1 && parsed <= 4096) {
                            setDeliveriesPerRun(parsed);
                          }
                        }
                      }}
                      onBlur={() => {
                        const clamped = Math.max(1, Math.min(4096, Number(deliveriesDraft) || 32));
                        setDeliveriesPerRun(clamped);
                        setDeliveriesDraft(String(clamped));
                      }}
                      style={{
                        width: 60,
                        padding: '4px 8px',
                        borderRadius: 6,
                        border: '1px solid #86efac',
                        fontSize: 11.2,
                        fontWeight: 700,
                        fontFamily: 'SF Mono,Menlo,monospace',
                      }}
                      data-testid="continuous-run-deliveries-n"
                    />
                    {[8, 16, 32, 64].map((n) => (
                      <button
                        key={n}
                        type="button"
                        className={`ck-sub-btn ${deliveriesPerRun === n ? 'on-l2' : ''}`}
                        style={{ padding: '3px 7px', fontSize: 10 }}
                        onClick={() => {
                          setDeliveriesPerRun(n);
                          setDeliveriesDraft(String(n));
                        }}
                      >
                        N={n}
                      </button>
                    ))}
                  </div>
                </label>
              </div>

              <div
                style={{
                  fontSize: 10.6,
                  lineHeight: 1.45,
                  color: '#1e3a8a',
                  background: '#eff6ff',
                  border: '1px solid #bfdbfe',
                  borderRadius: 7,
                  padding: '7px 10px',
                }}
                data-testid="cdr-delivery-size-explainer"
              >
                <strong>How Delivery Size (N={deliveriesPerRun}) works:</strong> CC actors author{' '}
                <strong># Patches</strong> across disjoint <code>C × D × R</code> slots, expanding into{' '}
                <strong># Combinations</strong>. Before compiling or using GPU time, the scheduler runs{' '}
                <strong>3 filters</strong> — <strong>1st Filter (Traits)</strong>,{' '}
                <strong>2nd Filter (Ledger &amp; VRAM)</strong>, and <strong>3rd Filter (Roofline + RSI)</strong> — and
                sends only the top <strong>{deliveriesPerRun}</strong> combinations to Lab for real GPU{' '}
                <strong>Predicted vs Actual</strong> measurement. Pick smaller N for faster iteration or larger N for wider search.
              </div>

              <label
                style={{
                  display: 'flex',
                  alignItems: 'center',
                  gap: 7,
                  fontSize: 11,
                  fontWeight: 700,
                  color: '#065f46',
                  cursor: 'pointer',
                }}
              >
                <input
                  type="checkbox"
                  checked={carryOverBest}
                  onChange={(e) => setCarryOverBest(e.target.checked)}
                  data-testid="factory-runs-continuous-run-carryover-checkbox"
                />
                <span>Start each later iteration from the previous iteration&apos;s best result</span>
              </label>
            </div>
          )}

          {/* Optional Collapsed Advanced Overrides Drawer (Issue #454 / #448) */}
          <details
            style={{
              padding: '8px 10px',
              borderRadius: 8,
              border: '1px solid #e2e8f0',
              background: '#f8fafc',
            }}
            data-testid="cdr-advanced-overrides-drawer"
          >
            <summary
              style={{
                cursor: 'pointer',
                fontSize: 11,
                fontWeight: 700,
                color: '#334155',
                display: 'flex',
                alignItems: 'center',
                gap: 8,
              }}
              data-testid="cdr-advanced-overrides-toggle"
            >
              <span>Advanced Overrides (Quant, KV, Shape, Starting Point, Diagnostics)</span>
              <span className={`ck-pill ${activeAdvancedCount > 0 ? 'ck-pill-amber' : 'ck-pill-muted'} ck-mono`} style={{ fontSize: 9.6 }}>
                {activeAdvancedCount > 0 ? `${activeAdvancedCount} active` : 'Auto · Intent Compiler'}
              </span>
            </summary>

            <div style={{ display: 'flex', flexDirection: 'column', gap: 10, marginTop: 10 }}>
              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
                <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
                  Quantization Lock
                  <select
                    value={weightQuant}
                    onChange={(e) => setWeightQuant(e.target.value)}
                    aria-label="Weight Quant"
                    style={{
                      width: '100%',
                      marginTop: 4,
                      padding: '6px 8px',
                      borderRadius: 7,
                      border: '1px solid #cbd5e1',
                      background: '#ffffff',
                      fontSize: 11,
                    }}
                    data-testid="cdr-weight-quant-select"
                  >
                    <option value="auto">Auto (inferred by Intent Compiler)</option>
                    {availableQuants.map((q) => (
                      <option key={q} value={q}>
                        {q}
                      </option>
                    ))}
                  </select>
                </label>

                <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
                  KV Cache Precision
                  <select
                    value={kvCache}
                    onChange={(e) => setKvCache(e.target.value)}
                    aria-label="KV Cache Precision"
                    style={{
                      width: '100%',
                      marginTop: 4,
                      padding: '6px 8px',
                      borderRadius: 7,
                      border: '1px solid #cbd5e1',
                      background: '#ffffff',
                      fontSize: 11,
                    }}
                    data-testid="cdr-kv-cache-select"
                  >
                    <option value="auto">Auto (inferred by Intent Compiler)</option>
                    {availableKvCaches.map((kv) => (
                      <option key={kv} value={kv}>
                        {kv}
                      </option>
                    ))}
                  </select>
                </label>
              </div>

              <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
                Dimension Shape Override (C × D × R) <span style={{ fontWeight: 500, color: '#64748b' }}>(auto-selected from N)</span>
                <div style={{ display: 'flex', gap: 4, marginTop: 4, alignItems: 'center', flexWrap: 'wrap' }}>
                  {PRESET_SHAPES.map((s) => (
                    <button
                      key={s}
                      type="button"
                      className={`ck-sub-btn ${dimensionShape === s ? 'on-l1' : ''}`}
                      style={{ padding: '4px 8px', fontSize: 10.5 }}
                      onClick={() => setDimensionShape(s)}
                      data-testid={`wave-shape-${s}`}
                    >
                      {s}
                    </button>
                  ))}
                  <input
                    type="text"
                    value={dimensionShape}
                    onChange={(e) => setDimensionShape(e.target.value)}
                    style={{
                      width: 66,
                      padding: '4px 6px',
                      borderRadius: 6,
                      border: '1px solid #cbd5e1',
                      background: '#ffffff',
                      fontSize: 10.8,
                      fontFamily: 'SF Mono,Menlo,monospace',
                    }}
                    aria-label="Custom C x D x R shape"
                    data-testid="wave-shape-input"
                  />
                </div>
              </label>

              <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
                Starting point
                <select
                  value={parentWinner}
                  onChange={(e) => setParentWinner(e.target.value)}
                  style={{
                    width: '100%',
                    marginTop: 4,
                    padding: '6px 8px',
                    borderRadius: 7,
                    border: '1px solid #cbd5e1',
                    background: '#ffffff',
                    fontSize: 11,
                  }}
                  data-testid="factory-runs-wave-intake-starting-point"
                >
                  {parentOptions.map((opt) => (
                    <option key={opt.value} value={opt.value}>
                      {opt.label}
                    </option>
                  ))}
                </select>
              </label>

              {continuousMode && targetProfile === 'bluezone-sm89' && (
                <div style={{ display: 'flex', alignItems: 'center', flexWrap: 'wrap', gap: 10, fontSize: 11 }}>
                  <label style={{ fontWeight: 700, color: '#334155' }}>
                    GPU diagnostics after scoring{' '}
                    <select
                      data-testid="factory-runs-kernel-profile-tier"
                      value={profileTier}
                      onChange={(e) => setProfileTier(e.target.value as typeof profileTier)}
                    >
                      <option value="off">Off</option>
                      <option value="tier3a">Kernel timings · nsys</option>
                      <option value="auto">Auto · counters when available</option>
                      <option value="tier3b">Timings + winner counters · ncu</option>
                    </select>
                  </label>
                  {profiling && (
                    <label style={{ fontWeight: 700, color: '#334155' }}>
                      Profile{' '}
                      <select
                        data-testid="factory-runs-kernel-profile-finalists"
                        value={finalists}
                        onChange={(e) => setFinalists(e.target.value === '3' ? 3 : 1)}
                      >
                        <option value={1}>Winner only</option>
                        <option value={3}>Top 3</option>
                      </select>
                    </label>
                  )}
                </div>
              )}
            </div>
          </details>

          {overrideConflicts.length > 0 && (
            <div
              role="status"
              style={{
                padding: '7px 10px',
                borderRadius: 8,
                border: '1px solid #f59e0b',
                background: '#fffbeb',
                color: '#92400e',
                fontSize: 10.8,
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                gap: 8,
                flexWrap: 'wrap',
              }}
              data-testid="cdr-override-conflict-warning"
            >
              <span>
                <strong>Prompt vs. Override Conflict:</strong> {overrideConflicts.join(' ')}
              </span>
              <button
                type="button"
                className="ck-sub-btn"
                style={{ fontSize: 10.2, padding: '2px 8px' }}
                onClick={() => {
                  setWeightQuant('auto');
                  setKvCache('auto');
                }}
              >
                Reset Overrides to Auto
              </button>
            </div>
          )}

          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            {continuousMode ? (
              <button
                type="button"
                className="ck-btn ck-btn-l2"
                style={{ padding: '6px 13px', fontSize: 11.2 }}
                disabled={isRunningCampaign || submitting || Boolean(continuousRuns?.blocker)}
                title={continuousRuns?.blocker?.message}
                onClick={() => void handleStartContinuousRun()}
                data-testid="factory-runs-continuous-run-submit"
              >
                <Repeat size={11} aria-hidden />
                <span>Start Continuous Run ({iterationsK} Iterations)</span>
              </button>
            ) : (
              <button
                type="button"
                className="ck-btn ck-btn-l1"
                style={{ padding: '6px 12px', fontSize: 11.2 }}
                disabled={(isTailnetCockpit() && (isRunningCampaign || submitting)) || Boolean(continuousRuns?.blocker)}
                title={continuousRuns?.blocker?.message}
                onClick={() => void handleSubmitSingleWave()}
                data-testid="factory-runs-wave-intake-submit"
              >
                <Play size={11} aria-hidden />
                <span>Launch C×D×R Wave</span>
              </button>
            )}
            {freshBluezoneAvailable && (
              <>
                <select
                  aria-label="Fresh Bluezone shape"
                  data-testid="factory-runs-fresh-bluezone-shape"
                  value={freshShape}
                  onChange={(event) => setFreshShape(event.target.value === '2x1x1' ? '2x1x1' : '4x1x4')}
                >
                  <option value="4x1x4">4×1×4 release</option>
                  <option value="2x1x1">2×1×1 smoke</option>
                </select>
                <button
                  type="button"
                  className="ck-btn ck-btn-l1"
                  disabled={isRunningCampaign || submitting || Boolean(continuousRuns?.blocker)}
                  title={continuousRuns?.blocker?.message}
                  onClick={() => void startCockpitRun(1, freshMatrix.C * freshMatrix.R, false, true)}
                  data-testid="factory-runs-fresh-bluezone-submit"
                >
                  <Play size={11} aria-hidden />
                  <span>Launch Q4_K_M · f16 KV</span>
                </button>
              </>
            )}
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ padding: '6px 12px', fontSize: 11.2 }}
              onClick={() => void handleCopyJson()}
              data-testid="factory-runs-wave-intake-copy"
            >
              <Copy size={11} aria-hidden />
              <span>Copy run request</span>
            </button>
            <span
              role="status"
              data-testid="factory-runs-wave-intake-feedback"
              style={{
                fontSize: 10.8,
                fontWeight: 650,
                color:
                  submitState.tone === 'ok'
                  ? 'var(--ck-l2)'
                    : submitState.tone === 'err'
                      ? 'var(--ck-danger)'
                      : 'var(--ck-amber)',
              }}
            >
              {submitState.message}
            </span>
          </div>
        </div>

        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <details className="ck-roof-box" style={{ margin: 0 }}>
            <summary data-testid="factory-runs-wave-request-preview">Run request JSON</summary>
            <pre className="ck-code-block" style={{ margin: 0, fontSize: 10.3, maxHeight: 175, overflow: 'auto' }}>
              {JSON.stringify(intentPayload, null, 2)}
            </pre>
          </details>

          {continuousMode && (
            <div
              style={{
                border: '1px solid #e2e8f0',
                borderRadius: 8,
                padding: '7px 10px',
                background: '#f8fafc',
                fontSize: 10.2,
              }}
              data-testid="continuous-run-schedule-preview"
            >
              <div style={{ fontWeight: 750, color: '#0f172a', marginBottom: 4 }}>
                Sequential Hill-Climb Carryover Schedule (Iter 1 → {iterationsK})
              </div>
              <div style={{ display: 'flex', flexWrap: 'wrap', gap: 4 }}>
                {schedulePreview.slice(0, 8).map((step) => (
                  <span
                    key={step.iteration}
                    className="ck-mono"
                    style={{
                      padding: '2px 6px',
                      borderRadius: 5,
                      background: step.iteration === 1 ? '#eff6ff' : '#ecfdf5',
                      color: step.iteration === 1 ? '#1d4ed8' : '#047857',
                      border: `1px solid ${step.iteration === 1 ? '#bfdbfe' : '#a7f3d0'}`,
                      fontSize: 9.4,
                    }}
                  >
                    #{step.iteration}: {step.parentWinner ?? 'baseline'} ({step.cumulativeDeliveries})
                  </span>
                ))}
                {schedulePreview.length > 8 && (
                  <span className="ck-mono" style={{ fontSize: 9.4, color: '#64748b', padding: '2px 4px' }}>
                    … +{schedulePreview.length - 8} more ({schedulePreview[schedulePreview.length - 1].cumulativeDeliveries} total)
                  </span>
                )}
              </div>
            </div>
          )}
        </div>
      </div>
    </div>
  );
}
