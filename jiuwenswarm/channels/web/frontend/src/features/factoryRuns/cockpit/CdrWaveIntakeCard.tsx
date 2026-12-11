import { useMemo, useState } from 'react';
import { Copy, Play } from 'lucide-react';
import type { CdrWavesPayload } from './cockpitApi';
import { HARDWARE_MODEL_PROFILES, type HardwareProfileId } from './cockpitModel';
import { getApiBase } from '../../../utils/env';

interface CdrWaveIntakeCardProps {
  cdrWaves?: CdrWavesPayload | null;
  defaultProfile?: HardwareProfileId;
  initialParentWinner?: string;
}

const PRESET_SHAPES = ['4x2x2', '8x2x4', '1x2x8'] as const;

const PROMPT_PRESETS: Array<{
  label: string;
  profile: HardwareProfileId;
  shape: string;
  prompt: string;
}> = [
  {
    label: 'Granite Big-Jump (bluezone-sm89)',
    profile: 'bluezone-sm89',
    shape: '8x2x4',
    prompt:
      'Accelerate Granite-4.0-H-Tiny (7B-A1B) useful decode throughput on bluezone-sm89 (2x RTX 4080 SUPER, 16,376 MiB VRAM/card) across Q4_K_M and Q2_K strata with Stage 1 & greedy parity gates.',
  },
  {
    label: 'MiMo IQ2_XS (spark-gb10)',
    profile: 'spark-gb10',
    shape: '4x2x2',
    prompt:
      'Optimize MiMo (>200B MoE) decode throughput and Client TTFT on spark-gb10 (DGX Spark GB10, 108 GiB cgroup cap) with paired baseline vs candidate verification.',
  },
];

export function CdrWaveIntakeCard({
  cdrWaves,
  defaultProfile = 'bluezone-sm89',
  initialParentWinner = '',
}: CdrWaveIntakeCardProps) {
  const [prompt, setPrompt] = useState<string>(PROMPT_PRESETS[0].prompt);
  const [targetProfile, setTargetProfile] = useState<HardwareProfileId>(defaultProfile);
  const [dimensionShape, setDimensionShape] = useState<string>('8x2x4');
  const [parentWinner, setParentWinner] = useState<string>(initialParentWinner);
  const [submitState, setSubmitState] = useState<{ tone: 'idle' | 'ok' | 'info' | 'err'; message: string }>({
    tone: 'idle',
    message: '',
  });

  const parentOptions = useMemo(() => {
    const opts: Array<{ value: string; label: string }> = [
      { value: '', label: 'None (start from GPU stock baseline)' },
    ];
    for (const step of cdrWaves?.carryover_progression ?? []) {
      opts.push({
        value: `${step.wave_id}:${step.best_candidate_id}`,
        label: `${step.label} → ${step.best_candidate_id} (${step.best_decode_tok_s.toFixed(1)} tok/s${
          step.best_speedup_x ? ` · ${step.best_speedup_x.toFixed(3)}×` : ''
        })`,
      });
    }
    return opts;
  }, [cdrWaves?.carryover_progression]);

  const shapeSummary = useMemo(() => {
    const m = dimensionShape.trim().match(/^(\d+)\s*[x×]\s*(\d+)\s*[x×]\s*(\d+)$/i);
    if (!m) return null;
    const c = Number(m[1]);
    const d = Number(m[2]);
    const r = Number(m[3]);
    if (c > 0 && d > 0 && r > 0) {
      return { C: c, D: d, R: r, total: c * d * r };
    }
    return null;
  }, [dimensionShape]);

  const intentPayload = useMemo(() => {
    const prof = HARDWARE_MODEL_PROFILES[targetProfile];
    return {
      schema: 'factory.cdr-wave-intent/1',
      objective: prompt.trim(),
      target_profile: prof.id,
      model: prof.id === 'bluezone-sm89' ? 'Granite-4.0-H-Tiny' : 'MiMo',
      dimension_shape: shapeSummary ? { C: shapeSummary.C, D: shapeSummary.D, R: shapeSummary.R } : dimensionShape.trim(),
      parent_winner: parentWinner || null,
      hardware_guard: {
        memory_kind: prof.memoryKind,
        memory_cap: `${prof.memoryCapValue} ${prof.memoryCapUnit}`,
        peak_bandwidth_gbs: prof.peakBandwidthGBs,
      },
    };
  }, [dimensionShape, parentWinner, prompt, shapeSummary, targetProfile]);

  const handleCopyJson = async () => {
    try {
      await navigator.clipboard.writeText(JSON.stringify(intentPayload, null, 2));
      setSubmitState({ tone: 'ok', message: 'Copied declarative C×D×R intent.json to clipboard.' });
    } catch {
      setSubmitState({ tone: 'info', message: 'Clipboard unavailable — copy the JSON block below directly.' });
    }
  };

  const handleSubmit = async () => {
    if (!prompt.trim()) {
      setSubmitState({ tone: 'err', message: 'Enter a plain-English optimization prompt first.' });
      return;
    }
    setSubmitState({ tone: 'info', message: 'Submitting declarative C×D×R wave intent to Studio...' });
    try {
      const resp = await fetch(`${getApiBase()}/api/factory/intents`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({
          requirement: prompt.trim(),
          target_profile: intentPayload.target_profile,
          dimension_shape: intentPayload.dimension_shape,
          parent_winner: intentPayload.parent_winner,
        }),
      });
      if (resp.status === 403) {
        setSubmitState({
          tone: 'info',
          message:
            'This :19210 preview port runs in read-only mode (HTTP 403). Use "Copy intent.json" to launch via Studio or CLI.',
        });
        return;
      }
      if (!resp.ok) {
        const txt = await resp.text().catch(() => '');
        setSubmitState({ tone: 'err', message: `Studio returned HTTP ${resp.status}: ${txt.slice(0, 140)}` });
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
        message: `Direct POST unavailable (${err instanceof Error ? err.message : String(err)}). Copy intent.json below to dispatch.`,
      });
    }
  };

  return (
    <div className="ck-card" style={{ borderTop: '3px solid #2563eb' }} data-testid="cdr-wave-intake-card">
      <div className="ck-card-title" style={{ flexWrap: 'wrap' }}>
        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <span>Simple Prompt &amp; C × D × R Combinatorial Wave Intake</span>
          {shapeSummary && (
            <span className="ck-pill ck-pill-l1 ck-mono" style={{ fontSize: 9.8 }}>
              {shapeSummary.C}C × {shapeSummary.D}D × {shapeSummary.R}R = {shapeSummary.total} combos
            </span>
          )}
        </div>
        <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
          {PROMPT_PRESETS.map((preset) => (
            <button
              key={preset.label}
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ padding: '3px 9px', fontSize: 10.5 }}
              onClick={() => {
                setPrompt(preset.prompt);
                setTargetProfile(preset.profile);
                setDimensionShape(preset.shape);
              }}
            >
              Preset: {preset.label}
            </button>
          ))}
        </div>
      </div>

      <div className="ck-grid-2" style={{ gap: 12, alignItems: 'start' }}>
        <div style={{ display: 'flex', flexDirection: 'column', gap: 8 }}>
          <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
            Plain-English Optimization Prompt
            <textarea
              rows={3}
              value={prompt}
              onChange={(e) => setPrompt(e.target.value)}
              placeholder="Describe the target model, hardware profile, and decode/TTFT objective..."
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
              data-testid="wave-intake-prompt"
            />
          </label>

          <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: 8 }}>
            <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
              Target Profile
              <select
                value={targetProfile}
                onChange={(e) => setTargetProfile(e.target.value as HardwareProfileId)}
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
                <option value="bluezone-sm89">bluezone-sm89 (2× RTX 4080 SUPER · Granite-4.0-H-Tiny)</option>
                <option value="spark-gb10">spark-gb10 (DGX Spark GB10 · MiMo)</option>
              </select>
            </label>

            <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
              Dimension Shape (C × D × R)
              <div style={{ display: 'flex', gap: 4, marginTop: 4, alignItems: 'center' }}>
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
                    fontSize: 10.8,
                    fontFamily: 'SF Mono,Menlo,monospace',
                  }}
                  aria-label="Custom C x D x R shape"
                  data-testid="wave-shape-input"
                />
              </div>
            </label>
          </div>

          <label style={{ fontSize: 11, fontWeight: 700, color: '#334155' }}>
            Parent Winner Carryover (<code>parent_winner</code>)
            <select
              value={parentWinner}
              onChange={(e) => setParentWinner(e.target.value)}
              style={{
                width: '100%',
                marginTop: 4,
                padding: '6px 8px',
                borderRadius: 7,
                border: '1px solid #cbd5e1',
                fontSize: 11,
              }}
              data-testid="wave-intake-parent"
            >
              {parentOptions.map((opt) => (
                <option key={opt.value} value={opt.value}>
                  {opt.label}
                </option>
              ))}
            </select>
          </label>

          <div style={{ display: 'flex', gap: 8, alignItems: 'center', flexWrap: 'wrap' }}>
            <button
              type="button"
              className="ck-btn ck-btn-l1"
              style={{ padding: '6px 12px', fontSize: 11.2 }}
              onClick={() => void handleSubmit()}
              data-testid="wave-intake-submit"
            >
              <Play size={11} aria-hidden />
              <span>Launch C×D×R Wave</span>
            </button>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              style={{ padding: '6px 12px', fontSize: 11.2 }}
              onClick={() => void handleCopyJson()}
              data-testid="wave-intake-copy"
            >
              <Copy size={11} aria-hidden />
              <span>Copy intent.json</span>
            </button>
            {submitState.message && (
              <span
                style={{
                  fontSize: 10.8,
                  fontWeight: 650,
                  color:
                    submitState.tone === 'ok'
                      ? '#059669'
                      : submitState.tone === 'err'
                        ? '#dc2626'
                        : '#b45309',
                }}
              >
                {submitState.message}
              </span>
            )}
          </div>
        </div>

        <div className="ck-roof-box" style={{ margin: 0 }}>
          <div className="ck-roof-box-title" style={{ color: '#1d4ed8' }}>
            <span>Declarative Wave Intent Preview (intent.json)</span>
            <span className="ck-mono" style={{ fontSize: 9.8 }}>{targetProfile}</span>
          </div>
          <pre className="ck-code-block" style={{ margin: 0, fontSize: 10.4, maxHeight: 196, overflow: 'auto' }}>
            {JSON.stringify(intentPayload, null, 2)}
          </pre>
        </div>
      </div>
    </div>
  );
}
