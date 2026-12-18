import { useEffect, useMemo, useState } from 'react';
import {
  ArrowRight,
  CheckCircle2,
  Cpu,
  MessageSquare,
  Play,
  Plug,
  Send,
  ShieldCheck,
  Sparkles,
  Square,
  Zap,
} from 'lucide-react';
import {
  cockpitApi,
  type CockpitModelCatalogPayload,
  type CockpitPreflightPayload,
  type ContinuousRunCampaign,
} from './cockpitApi';
import { sortModelsForTargetProfile, type HardwareProfileId } from './cockpitModel';
import {
  SIMPLE_BUDGET_PRESETS,
  SIMPLE_HARDWARE_OPTIONS,
  defaultSimplePlan,
  deriveSimpleProgressState,
  extractBestSimpleResult,
  extractRecentSimpleImprovements,
  extractClarificationFollowUp,
  parseOptimizeChatMessage,
  type ClarificationChoice,
  type SimpleBudgetPresetId,
  type SimpleOptimizationPlan,
} from './optimizeModel';
import { ConnectLabModal } from './ConnectLabModal';
import { useCockpitSnapshot } from './useCockpitSnapshot';
import './cockpit.css';

interface OptimizeMyModelViewProps {
  onOpenDevCockpit: () => void;
}

interface ChatTurn {
  id: string;
  role: 'user' | 'assistant';
  text: string;
  choices?: ClarificationChoice[];
}

const PROGRESS_STEPS = [
  { key: 'preparing', label: 'Preparing' },
  { key: 'designing', label: 'Designing Optimizations' },
  { key: 'testing', label: 'Testing on GPU' },
  { key: 'ready', label: 'Ready' },
] as const;

const QUICK_PROMPTS = [
  'Speed up Granite on Bluezone without losing accuracy, I have 15 minutes',
  'Optimize LFM2.5-24B on Bluezone with exact accuracy (45 minutes)',
  'Run a deep optimization on Granite for maximum throughput',
];

export function OptimizeMyModelView({ onOpenDevCockpit }: OptimizeMyModelViewProps) {
  const { snapshot, loading, error: snapshotError, refresh } = useCockpitSnapshot();
  const [catalog, setCatalog] = useState<CockpitModelCatalogPayload | null>(null);
  const [catalogError, setCatalogError] = useState<string | null>(null);
  const [plan, setPlan] = useState<SimpleOptimizationPlan>(() => defaultSimplePlan([], 'bluezone-sm89'));
  const [modelInitialized, setModelInitialized] = useState(false);

  const [chatInput, setChatInput] = useState('');
  const [chatTurns, setChatTurns] = useState<ChatTurn[]>([
    {
      id: 'welcome',
      role: 'assistant',
      text: 'Tell me which model you want to speed up and how much time you have — or start right away with the recommended setup below.',
    },
  ]);

  const [submitting, setSubmitting] = useState(false);
  const [stopping, setStopping] = useState(false);
  const [launchError, setLaunchError] = useState<string | null>(null);
  const [launchErrorCode, setLaunchErrorCode] = useState<string | null>(null);
  const [clarificationDetail, setClarificationDetail] = useState<string | null>(null);
  const [launchNotice, setLaunchNotice] = useState<string | null>(null);
  const [localCampaign, setLocalCampaign] = useState<ContinuousRunCampaign | null>(null);
  const [preflight, setPreflight] = useState<CockpitPreflightPayload | null>(null);
  const [preflightLoading, setPreflightLoading] = useState(false);
  const [connectLabOpen, setConnectLabOpen] = useState(false);
  const [toast, setToast] = useState<string | null>(null);

  const loadPreflight = async (signal?: AbortSignal) => {
    setPreflightLoading(true);
    try {
      const data = await cockpitApi.fetchCockpitPreflight(signal);
      if (!signal?.aborted) {
        setPreflight(data);
      }
    } catch {
      // Offline/legacy mocks without /preflight gracefully skip banner
    } finally {
      if (!signal?.aborted) {
        setPreflightLoading(false);
      }
    }
  };

  useEffect(() => {
    const ctrl = new AbortController();
    void loadPreflight(ctrl.signal);
    return () => ctrl.abort();
  }, []);

  const showToast = (msg: string) => {
    setToast(msg);
    window.setTimeout(() => setToast((cur) => (cur === msg ? null : cur)), 3200);
  };

  useEffect(() => {
    let cancelled = false;
    void cockpitApi
      .getModels()
      .then((data) => {
        if (cancelled) return;
        setCatalog(data);
        setCatalogError(null);
        if (!modelInitialized) {
          setPlan(defaultSimplePlan(data.models ?? [], 'bluezone-sm89'));
          setModelInitialized(true);
        }
      })
      .catch(() => {
        if (!cancelled) {
          setCatalogError('Could not load available models from the Factory server. Check that the server is running and reachable.');
        }
      });
    return () => {
      cancelled = true;
    };
  }, [modelInitialized]);

  const compatibleModels = useMemo(() => {
    const all = catalog?.models ?? [];
    const matching = all.filter(
      (m) => m.compatible_targets.length === 0 || m.compatible_targets.includes(plan.targetProfile),
    );
    return sortModelsForTargetProfile(matching.length > 0 ? matching : all, plan.targetProfile);
  }, [catalog, plan.targetProfile]);

  const activeCampaign = useMemo(() => {
    const campaigns = snapshot?.continuous_runs?.campaigns ?? [];
    const activeId = snapshot?.continuous_runs?.active_campaign_id;
    const serverActive = activeId ? campaigns.find((c) => c.campaign_id === activeId) : null;
    if (serverActive) return serverActive;
    if (localCampaign) {
      const updated = campaigns.find((c) => c.campaign_id === localCampaign.campaign_id);
      return updated ?? localCampaign;
    }
    return campaigns[0] ?? null;
  }, [localCampaign, snapshot?.continuous_runs]);

  const blockerMessage = snapshot?.continuous_runs?.blocker?.message ?? null;
  const progress = useMemo(
    () => deriveSimpleProgressState(activeCampaign, blockerMessage),
    [activeCampaign, blockerMessage],
  );
  const bestResult = useMemo(
    () => extractBestSimpleResult(snapshot, plan.targetProfile),
    [snapshot, plan.targetProfile],
  );
  const recentImprovements = useMemo(
    () => extractRecentSimpleImprovements(snapshot, plan.targetProfile, 4),
    [snapshot, plan.targetProfile],
  );
  const clarificationFollowUp = useMemo(
    () =>
      extractClarificationFollowUp({
        campaign: activeCampaign,
        errorText: clarificationDetail ?? launchError,
        errorCode: launchErrorCode,
        currentPlan: plan,
        models: catalog?.models ?? [],
      }),
    [activeCampaign, catalog?.models, clarificationDetail, launchError, launchErrorCode, plan],
  );

  const handleChatSend = (overrideText?: string) => {
    const text = (overrideText ?? chatInput).trim();
    if (!text) return;
    const parsed = parseOptimizeChatMessage(text, catalog?.models ?? [], plan);
    setPlan(parsed.plan);
    setChatTurns((prev) => [
      ...prev,
      { id: `u-${Date.now()}`, role: 'user', text },
      {
        id: `a-${Date.now() + 1}`,
        role: 'assistant',
        text: parsed.assistantReply,
        choices: parsed.needsClarification ? parsed.clarificationChoices : undefined,
      },
    ]);
    if (!overrideText) setChatInput('');
    setLaunchError(null);
  };

  const handlePickClarification = (choice: ClarificationChoice) => {
    setPlan((prev) => ({ ...prev, ...choice.patch }));
    setChatTurns((prev) => [
      ...prev,
      { id: `u-c-${Date.now()}`, role: 'user', text: choice.label },
      { id: `a-c-${Date.now() + 1}`, role: 'assistant', text: choice.replySummary },
    ]);
    setLaunchError(null);
    setLaunchErrorCode(null);
    setClarificationDetail(null);
  };

  const handleChangeTarget = (nextTarget: HardwareProfileId) => {
    const nextDefault = defaultSimplePlan(catalog?.models ?? [], nextTarget);
    setPlan((prev) => ({
      ...prev,
      targetProfile: nextTarget,
      modelId: nextDefault.modelId,
      modelLabel: nextDefault.modelLabel,
      goal: nextDefault.goal,
    }));
    setLaunchError(null);
  };

  const handleChangeModel = (nextModelId: string) => {
    const hit = compatibleModels.find((m) => m.model_id === nextModelId);
    const label = hit?.label ?? nextModelId;
    const hwLabel = SIMPLE_HARDWARE_OPTIONS.find((h) => h.id === plan.targetProfile)?.shortLabel ?? plan.targetProfile;
    setPlan((prev) => ({
      ...prev,
      modelId: nextModelId,
      modelLabel: label,
      goal: `Speed up ${label} on ${hwLabel} while keeping exact output accuracy.`,
    }));
    setLaunchError(null);
  };

  const handleStartOptimization = async () => {
    if (!plan.goal.trim()) {
      setLaunchError('Please enter a short optimization goal before starting.');
      return;
    }
    const budget = SIMPLE_BUDGET_PRESETS[plan.budgetId];
    setSubmitting(true);
    setLaunchError(null);
    setLaunchErrorCode(null);
    setClarificationDetail(null);
    setLaunchNotice('Starting optimization run…');
    try {
      const res = await cockpitApi.startContinuousRun({
        prompt: plan.goal.trim(),
        target_profile: plan.targetProfile,
        iterations_k: budget.iterationsK,
        deliveries_per_run: budget.deliveriesPerRun,
        dimension_shape: 'auto',
        carry_over_best: true,
        model_id: plan.modelId,
      });
      if (res.ok && res.campaign) {
        setLocalCampaign(res.campaign);
        setLaunchNotice('Optimization started — tracking live progress below.');
        void refresh();
        return;
      }
      if (res.status === 401 || res.status === 403) {
        setLaunchNotice(null);
        setLaunchError(
          res.status === 403
            ? 'This port is running in read-only preview mode. Open the operator Cockpit (:19210 or local factory-cockpit) to start optimizations.'
            : 'Operator sign-in is required to start an optimization.',
        );
        return;
      }
      const errText = String(res.message || res.detail || 'Could not start optimization. Check Connect Lab and environment configuration.').slice(0, 260);
      const errCode = res.detail ?? null;
      const followUp = extractClarificationFollowUp({
        errorText: errText,
        errorCode: errCode,
        currentPlan: plan,
        models: catalog?.models ?? [],
      });
      setLaunchNotice(null);
      if (followUp) {
        setLaunchErrorCode(errCode || 'clarification_required');
        setClarificationDetail(errText);
        setLaunchError(null);
        setChatTurns((prev) => [
          ...prev,
          {
            id: `a-clarify-${Date.now()}`,
            role: 'assistant',
            text: followUp.question,
            choices: followUp.choices,
          },
        ]);
        return;
      }
      setLaunchErrorCode(errCode);
      setLaunchError(errText);
    } catch {
      setLaunchNotice(null);
      setLaunchError('Could not reach the Cockpit server. Verify the server is running and try again.');
    } finally {
      setSubmitting(false);
    }
  };

  const handleStopOptimization = async () => {
    if (!activeCampaign) return;
    setStopping(true);
    try {
      const res = await cockpitApi.stopContinuousRunAfterCurrent(activeCampaign.campaign_id);
      if (res.ok && res.campaign) {
        setLocalCampaign(res.campaign);
        showToast('Will stop after the current round finishes.');
        void refresh();
      }
    } finally {
      setStopping(false);
    }
  };

  const labOnline = snapshot?.loops.lab.status === 'live';

  return (
    <div
      className="sf-cockpit"
      data-testid="optimize-my-model-view"
      style={{
        minHeight: '100vh',
        background: '#f8fafc',
        color: '#0f172a',
        display: 'flex',
        flexDirection: 'column',
      }}
    >
      {/* Clean User-First Header */}
      <header
        style={{
          background: '#0f172a',
          color: '#f8fafc',
          padding: '12px 24px',
          display: 'flex',
          alignItems: 'center',
          justifyContent: 'space-between',
          gap: 12,
          flexWrap: 'wrap',
          borderBottom: '1px solid #1e293b',
        }}
      >
        <div style={{ display: 'flex', alignItems: 'center', gap: 10 }}>
          <div
            style={{
              width: 30,
              height: 30,
              borderRadius: 8,
              background: 'linear-gradient(135deg, #2563eb, #10b981)',
              display: 'inline-flex',
              alignItems: 'center',
              justifyContent: 'center',
            }}
          >
            <Zap size={16} color="#fff" aria-hidden />
          </div>
          <div>
            <div style={{ fontSize: 14.5, fontWeight: 800, letterSpacing: '-0.01em' }}>
              Optimize My Model
            </div>
            <div style={{ fontSize: 11, color: '#94a3b8' }}>
              Simple 3-Step Inference Acceleration · JiuwenSwarm Software Factory
            </div>
          </div>
        </div>

        <div style={{ display: 'flex', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
          <button
            type="button"
            onClick={() => setConnectLabOpen(true)}
            data-testid="optimize-connect-lab-btn"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              padding: '6px 11px',
              borderRadius: 8,
              border: '1px solid #334155',
              background: '#1e293b',
              color: '#e2e8f0',
              fontSize: 11.5,
              fontWeight: 600,
              cursor: 'pointer',
            }}
          >
            <span
              style={{
                width: 7,
                height: 7,
                borderRadius: '50%',
                background: labOnline ? '#10b981' : '#f59e0b',
              }}
            />
            <Plug size={12} aria-hidden />
            <span>{labOnline ? 'GPU Lab Connected' : 'Connect GPU Lab'}</span>
          </button>

          <button
            type="button"
            onClick={onOpenDevCockpit}
            data-testid="optimize-open-dev-cockpit"
            style={{
              display: 'inline-flex',
              alignItems: 'center',
              gap: 6,
              padding: '6px 12px',
              borderRadius: 8,
              border: '1px solid #3b82f6',
              background: 'rgba(37, 99, 235, 0.16)',
              color: '#bfdbfe',
              fontSize: 11.5,
              fontWeight: 700,
              cursor: 'pointer',
            }}
          >
            <span>Open Developer Cockpit</span>
            <ArrowRight size={12} aria-hidden />
          </button>
        </div>
      </header>

      {(catalogError || snapshotError) && (
        <div
          role="alert"
          data-testid="optimize-server-error-banner"
          style={{
            background: '#fef2f2',
            borderBottom: '1px solid #fecaca',
            color: '#991b1b',
            padding: '10px 24px',
            fontSize: 12.5,
            fontWeight: 600,
            display: 'flex',
            alignItems: 'center',
            justifyContent: 'space-between',
            gap: 12,
          }}
        >
          <span>{catalogError ?? snapshotError}</span>
          <button
            type="button"
            onClick={() => {
              setCatalogError(null);
              void refresh();
              void cockpitApi
                .getModels()
                .then((data) => {
                  setCatalog(data);
                  setCatalogError(null);
                  if (!modelInitialized) {
                    setPlan(defaultSimplePlan(data.models ?? [], plan.targetProfile));
                    setModelInitialized(true);
                  }
                })
                .catch(() => {
                  setCatalogError('Still unable to reach the Factory server. Verify the host URL and server status.');
                });
            }}
            style={{
              border: '1px solid #fca5a5',
              background: '#fff',
              color: '#991b1b',
              borderRadius: 6,
              padding: '4px 10px',
              fontSize: 11.5,
              fontWeight: 700,
              cursor: 'pointer',
            }}
          >
            Retry
          </button>
        </div>
      )}

      {/* Main 3-Step Container */}
      <main
        style={{
          width: '100%',
          maxWidth: 1080,
          margin: '0 auto',
          padding: '22px 20px 40px',
          display: 'flex',
          flexDirection: 'column',
          gap: 18,
          boxSizing: 'border-box',
        }}
      >
        {/* STEP 1: Conversational Intent Intake + Inline Optimization Card */}
        <section
          className="ck-card"
          data-testid="optimize-step-1"
          style={{ padding: 20, borderTop: '3px solid #2563eb', display: 'flex', flexDirection: 'column', gap: 14 }}
        >
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span className="ck-pill ck-pill-l1" style={{ fontWeight: 800 }}>STEP 1</span>
              <h1 style={{ margin: 0, fontSize: 16, fontWeight: 800, color: '#0f172a' }}>
                Describe Your Goal &amp; Pick Model
              </h1>
            </div>
            <span style={{ fontSize: 11.5, color: '#64748b' }}>
              Chat naturally or adjust the card directly — exact accuracy is preserved automatically.
            </span>
          </div>

          {/* Chat-Driven Intent Compiler Thread */}
          <div
            data-testid="optimize-chat-thread"
            style={{
              background: '#f8fafc',
              border: '1px solid #e2e8f0',
              borderRadius: 10,
              padding: 12,
              display: 'flex',
              flexDirection: 'column',
              gap: 8,
              maxHeight: 220,
              overflowY: 'auto',
            }}
          >
            {chatTurns.map((turn) => (
              <div
                key={turn.id}
                style={{
                  alignSelf: turn.role === 'user' ? 'flex-end' : 'flex-start',
                  maxWidth: '88%',
                  background: turn.role === 'user' ? '#2563eb' : '#ffffff',
                  color: turn.role === 'user' ? '#ffffff' : '#0f172a',
                  border: turn.role === 'user' ? 'none' : '1px solid #e2e8f0',
                  borderRadius: 10,
                  padding: '8px 12px',
                  fontSize: 12.2,
                  lineHeight: 1.45,
                }}
              >
                {turn.role === 'assistant' && (
                  <div style={{ display: 'flex', alignItems: 'center', gap: 5, fontSize: 10.5, fontWeight: 700, color: '#2563eb', marginBottom: 3 }}>
                    <Sparkles size={11} aria-hidden />
                    <span>Intent Assistant</span>
                  </div>
                )}
                <div>{turn.text}</div>
                {turn.choices && turn.choices.length > 0 && (
                  <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', marginTop: 8 }} data-testid="optimize-clarification-choices">
                    {turn.choices.map((choice) => (
                      <button
                        key={choice.label}
                        type="button"
                        onClick={() => handlePickClarification(choice)}
                        className="ck-btn ck-btn-l1"
                        style={{ padding: '4px 10px', fontSize: 11 }}
                      >
                        {choice.label}
                      </button>
                    ))}
                  </div>
                )}
              </div>
            ))}
          </div>

          {/* Chat Composer + Quick Prompts */}
          <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
            <div style={{ display: 'flex', gap: 8 }}>
              <input
                type="text"
                value={chatInput}
                onChange={(e) => setChatInput(e.target.value)}
                onKeyDown={(e) => {
                  if (e.key === 'Enter') {
                    e.preventDefault();
                    handleChatSend();
                  }
                }}
                placeholder="e.g. Speed up Granite on Bluezone without losing accuracy, I have 15 minutes"
                data-testid="optimize-chat-input"
                style={{
                  flex: 1,
                  padding: '9px 12px',
                  borderRadius: 8,
                  border: '1px solid #cbd5e1',
                  fontSize: 12.5,
                  color: '#0f172a',
                  background: '#fff',
                }}
              />
              <button
                type="button"
                className="ck-btn ck-btn-ghost"
                onClick={() => handleChatSend()}
                data-testid="optimize-chat-send-btn"
                style={{ padding: '8px 14px', fontSize: 12, whiteSpace: 'nowrap' }}
              >
                <Send size={12} aria-hidden />
                <span>Update Plan</span>
              </button>
            </div>
            <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap', alignItems: 'center' }}>
              <span style={{ fontSize: 11, color: '#64748b', display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                <MessageSquare size={11} aria-hidden />
                <span>Try:</span>
              </span>
              {QUICK_PROMPTS.map((q) => (
                <button
                  key={q}
                  type="button"
                  onClick={() => handleChatSend(q)}
                  style={{
                    border: '1px solid #e2e8f0',
                    background: '#fff',
                    color: '#334155',
                    borderRadius: 999,
                    padding: '3px 10px',
                    fontSize: 11,
                    cursor: 'pointer',
                  }}
                >
                  {q}
                </button>
              ))}
            </div>
          </div>

          {/* Inline Human-Readable Optimization Card */}
          <div
            data-testid="optimize-plan-card"
            style={{
              background: '#ffffff',
              border: '1px solid #bfdbfe',
              borderRadius: 10,
              padding: 16,
              display: 'flex',
              flexDirection: 'column',
              gap: 12,
            }}
          >
            <div style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: 12 }}>
              <label style={{ display: 'flex', flexDirection: 'column', gap: 5, fontSize: 12, fontWeight: 700, color: '#0f172a' }}>
                <span>Model</span>
                <select
                  aria-label="Model"
                  data-testid="optimize-model-select"
                  value={plan.modelId}
                  onChange={(e) => handleChangeModel(e.target.value)}
                  style={{
                    padding: '9px 10px',
                    borderRadius: 8,
                    border: '1px solid #cbd5e1',
                    fontSize: 12.5,
                    background: '#fff',
                    color: '#0f172a',
                  }}
                >
                  {compatibleModels.length === 0 ? (
                    <option value={plan.modelId}>{plan.modelLabel}</option>
                  ) : (
                    compatibleModels.map((m) => (
                      <option key={m.model_id} value={m.model_id}>
                        {m.label}
                      </option>
                    ))
                  )}
                </select>
              </label>

              <label style={{ display: 'flex', flexDirection: 'column', gap: 5, fontSize: 12, fontWeight: 700, color: '#0f172a' }}>
                <span>Target Machine</span>
                <select
                  aria-label="Target Machine"
                  data-testid="optimize-target-select"
                  value={plan.targetProfile}
                  onChange={(e) => handleChangeTarget(e.target.value as HardwareProfileId)}
                  style={{
                    padding: '9px 10px',
                    borderRadius: 8,
                    border: '1px solid #cbd5e1',
                    fontSize: 12.5,
                    background: '#fff',
                    color: '#0f172a',
                  }}
                >
                  {SIMPLE_HARDWARE_OPTIONS.map((hw) => (
                    <option key={hw.id} value={hw.id}>
                      {hw.label}
                    </option>
                  ))}
                </select>
              </label>
            </div>

            <label style={{ display: 'flex', flexDirection: 'column', gap: 5, fontSize: 12, fontWeight: 700, color: '#0f172a' }}>
              <span>Optimization Goal</span>
              <textarea
                rows={2}
                value={plan.goal}
                onChange={(e) => setPlan((prev) => ({ ...prev, goal: e.target.value }))}
                data-testid="optimize-goal-input"
                style={{
                  padding: '9px 11px',
                  borderRadius: 8,
                  border: '1px solid #cbd5e1',
                  fontSize: 12.5,
                  color: '#0f172a',
                  resize: 'vertical',
                  fontFamily: 'inherit',
                }}
              />
            </label>

            <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: 10 }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                <span style={{ fontSize: 11.5, fontWeight: 700, color: '#475569' }}>Time Budget:</span>
                {(Object.keys(SIMPLE_BUDGET_PRESETS) as SimpleBudgetPresetId[]).map((bid) => {
                  const preset = SIMPLE_BUDGET_PRESETS[bid];
                  const active = plan.budgetId === bid;
                  return (
                    <button
                      key={bid}
                      type="button"
                      onClick={() => setPlan((prev) => ({ ...prev, budgetId: bid }))}
                      data-testid={`optimize-budget-${bid}`}
                      style={{
                        padding: '5px 11px',
                        borderRadius: 999,
                        border: `1px solid ${active ? '#2563eb' : '#cbd5e1'}`,
                        background: active ? '#eff6ff' : '#fff',
                        color: active ? '#1d4ed8' : '#475569',
                        fontSize: 11.5,
                        fontWeight: active ? 700 : 500,
                        cursor: 'pointer',
                      }}
                    >
                      {preset.label}
                    </button>
                  );
                })}
                <span className="ck-pill ck-pill-l2" style={{ fontSize: 10.5 }}>
                  <ShieldCheck size={11} aria-hidden style={{ marginRight: 3 }} />
                  Exact Accuracy Guard
                </span>
              </div>

              <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
                {progress.isRunning && (
                  <button
                    type="button"
                    className="ck-btn ck-btn-ghost"
                    disabled={stopping}
                    onClick={() => void handleStopOptimization()}
                    data-testid="optimize-stop-btn"
                  >
                    <Square size={12} aria-hidden />
                    <span>{stopping ? 'Stopping…' : 'Stop After Round'}</span>
                  </button>
                )}
                <button
                  type="button"
                  className="ck-btn ck-btn-l2"
                  disabled={submitting || progress.isRunning || Boolean(blockerMessage)}
                  title={blockerMessage ?? undefined}
                  onClick={() => void handleStartOptimization()}
                  data-testid="optimize-start-btn"
                  style={{ padding: '9px 18px', fontSize: 13, fontWeight: 800 }}
                >
                  <Play size={13} aria-hidden />
                  <span>{submitting ? 'Starting…' : progress.isRunning ? 'Optimization Running…' : 'Start Optimization'}</span>
                </button>
              </div>
            </div>

            {preflight && !preflight.ok && preflight.remediations.length > 0 && (
              <div
                role="alert"
                data-testid="optimize-preflight-banner"
                style={{
                  padding: '10px 12px',
                  borderRadius: 8,
                  border: '1px solid #f59e0b',
                  background: '#fffbeb',
                  color: '#92400e',
                  fontSize: 12,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 6,
                }}
              >
                <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', gap: 8, flexWrap: 'wrap' }}>
                  <strong>Environment Setup Required · {preflight.summary}</strong>
                  <div style={{ display: 'flex', gap: 6 }}>
                    <button
                      type="button"
                      className="ck-btn ck-btn-ghost"
                      disabled={preflightLoading}
                      onClick={() => void loadPreflight()}
                      data-testid="optimize-preflight-recheck"
                      style={{ padding: '4px 10px', fontSize: 11 }}
                    >
                      {preflightLoading ? 'Checking…' : 'Re-check Setup'}
                    </button>
                    <button
                      type="button"
                      className="ck-btn ck-btn-ghost"
                      onClick={() => setConnectLabOpen(true)}
                      style={{ padding: '4px 10px', fontSize: 11 }}
                    >
                      Open Connect Lab
                    </button>
                  </div>
                </div>
                {preflight.remediations.map((rem) => (
                  <div key={rem.id} style={{ fontSize: 11.4, lineHeight: 1.45 }} data-testid={`optimize-preflight-${rem.id}`}>
                    <strong>{rem.title}:</strong> {rem.message} — <span>{rem.action}</span>
                  </div>
                ))}
              </div>
            )}

            {clarificationFollowUp && (
              <div
                role="status"
                data-testid="optimize-clarification-followup"
                style={{
                  padding: '10px 12px',
                  borderRadius: 8,
                  border: '1px solid #93c5fd',
                  background: '#eff6ff',
                  color: '#1e3a8a',
                  fontSize: 12,
                  display: 'flex',
                  flexDirection: 'column',
                  gap: 8,
                }}
              >
                <div>
                  <strong>Quick Follow-Up Needed:</strong> {clarificationFollowUp.question}
                </div>
                <div style={{ display: 'flex', gap: 6, flexWrap: 'wrap' }}>
                  {clarificationFollowUp.choices.map((choice) => (
                    <button
                      key={choice.label}
                      type="button"
                      className="ck-btn ck-btn-l1"
                      onClick={() => handlePickClarification(choice)}
                      style={{ padding: '5px 11px', fontSize: 11.2 }}
                    >
                      {choice.label}
                    </button>
                  ))}
                </div>
              </div>
            )}

            {(launchError || blockerMessage) && (
              <div
                role="alert"
                data-testid="optimize-error-banner"
                style={{
                  padding: '10px 12px',
                  borderRadius: 8,
                  border: '1px solid #fca5a5',
                  background: '#fef2f2',
                  color: '#991b1b',
                  fontSize: 12,
                  fontWeight: 600,
                  display: 'flex',
                  justifyContent: 'space-between',
                  alignItems: 'center',
                  gap: 10,
                  flexWrap: 'wrap',
                }}
              >
                <span>{launchError || blockerMessage}</span>
                <button
                  type="button"
                  className="ck-btn ck-btn-ghost"
                  onClick={() => setConnectLabOpen(true)}
                  style={{ padding: '4px 10px', fontSize: 11 }}
                >
                  Open Connect Lab
                </button>
              </div>
            )}

            {launchNotice && !launchError && (
              <div
                role="status"
                data-testid="optimize-launch-status"
                style={{
                  padding: '8px 12px',
                  borderRadius: 8,
                  border: '1px solid #bbf7d0',
                  background: '#f0fdf4',
                  color: '#166534',
                  fontSize: 12,
                  fontWeight: 600,
                }}
              >
                {launchNotice}
              </div>
            )}
          </div>
        </section>

        {/* STEP 2: Plain-English 4-Step Progress */}
        <section className="ck-card" data-testid="optimize-step-2" style={{ padding: 20 }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8, marginBottom: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span className="ck-pill ck-pill-l1" style={{ fontWeight: 800 }}>STEP 2</span>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 800, color: '#0f172a' }}>
                Live Optimization Progress
              </h2>
            </div>
            <span
              className={`ck-pill ${
                progress.stage === 'ready'
                  ? 'ck-pill-l2'
                  : progress.stage === 'failed'
                    ? 'ck-pill-danger'
                    : progress.isRunning
                      ? 'ck-pill-l1'
                      : 'ck-pill-muted'
              }`}
              data-testid="optimize-progress-badge"
            >
              {progress.headline}
            </span>
          </div>

          <div
            data-testid="optimize-progress-stepper"
            style={{
              display: 'grid',
              gridTemplateColumns: 'repeat(4, minmax(0, 1fr))',
              gap: 10,
              marginBottom: 12,
            }}
          >
            {PROGRESS_STEPS.map((step, idx) => {
              const isDone = progress.stage === 'ready' || (progress.activeStepIndex > idx && progress.stage !== 'failed');
              const isCurrent = progress.activeStepIndex === idx && progress.stage !== 'ready';
              const isFailed = progress.stage === 'failed' && progress.activeStepIndex === idx;
              return (
                <div
                  key={step.key}
                  data-testid={`optimize-stage-${step.key}`}
                  style={{
                    padding: '10px 12px',
                    borderRadius: 9,
                    border: `1.5px solid ${
                      isFailed ? '#ef4444' : isDone ? '#10b981' : isCurrent ? '#2563eb' : '#e2e8f0'
                    }`,
                    background: isFailed ? '#fef2f2' : isDone ? '#ecfdf5' : isCurrent ? '#eff6ff' : '#f8fafc',
                    display: 'flex',
                    alignItems: 'center',
                    gap: 8,
                  }}
                >
                  <span
                    style={{
                      width: 22,
                      height: 22,
                      borderRadius: '50%',
                      display: 'inline-flex',
                      alignItems: 'center',
                      justifyContent: 'center',
                      fontSize: 11,
                      fontWeight: 800,
                      flexShrink: 0,
                      background: isFailed ? '#dc2626' : isDone ? '#059669' : isCurrent ? '#2563eb' : '#cbd5e1',
                      color: '#fff',
                    }}
                  >
                    {isDone ? '✓' : idx + 1}
                  </span>
                  <span style={{ fontSize: 12, fontWeight: 700, color: isFailed ? '#991b1b' : '#0f172a' }}>
                    {step.label}
                  </span>
                </div>
              );
            })}
          </div>

          <div style={{ fontSize: 12.2, color: progress.stage === 'failed' ? '#991b1b' : '#475569' }}>
            {progress.detail}
          </div>
          {progress.remediationHint && (
            <div
              role="alert"
              style={{
                marginTop: 8,
                padding: '8px 10px',
                borderRadius: 8,
                background: '#fffbeb',
                border: '1px solid #fde68a',
                color: '#92400e',
                fontSize: 11.8,
              }}
            >
              {progress.remediationHint}
            </div>
          )}
        </section>

        {/* STEP 3: Results Card (Before vs After, Speedup, Parity Verified) */}
        <section className="ck-card" data-testid="optimize-step-3" style={{ padding: 20, borderTop: '3px solid #10b981' }}>
          <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', flexWrap: 'wrap', gap: 8, marginBottom: 14 }}>
            <div style={{ display: 'flex', alignItems: 'center', gap: 8 }}>
              <span className="ck-pill ck-pill-l2" style={{ fontWeight: 800 }}>STEP 3</span>
              <h2 style={{ margin: 0, fontSize: 15, fontWeight: 800, color: '#0f172a' }}>
                Verified Speedup Results
              </h2>
            </div>
            {bestResult && (
              <span className="ck-pill ck-pill-l2" data-testid="optimize-parity-badge">
                <CheckCircle2 size={11} aria-hidden style={{ marginRight: 4 }} />
                {bestResult.parityVerified ? 'Parity Verified' : 'Measurement Recorded'}
              </span>
            )}
          </div>

          {!bestResult ? (
            <div
              data-testid={loading && !snapshot ? 'optimize-results-loading' : 'optimize-results-empty'}
              style={{
                padding: '22px 16px',
                borderRadius: 10,
                border: '1px dashed #cbd5e1',
                background: '#f8fafc',
                textAlign: 'center',
                color: '#475569',
              }}
            >
              <div style={{ fontSize: 13, fontWeight: 700, color: '#0f172a' }}>
                {loading && !snapshot
                  ? 'Loading verified GPU results…'
                  : 'No verified results for this hardware target yet'}
              </div>
              <div style={{ fontSize: 11.8, color: '#64748b', marginTop: 4 }}>
                {loading && !snapshot
                  ? 'Reading live benchmark measurements from the GPU Lab.'
                  : <>Click <strong>Start Optimization</strong> above to measure real Before vs. After token speed and accuracy parity on GPU.</>}
              </div>
            </div>
          ) : (
            <>
              <div
                data-testid="optimize-results-card"
                style={{
                  display: 'grid',
                  gridTemplateColumns: 'repeat(auto-fit, minmax(190px, 1fr))',
                  gap: 12,
                }}
              >
                <div style={{ background: '#f8fafc', border: '1px solid #e2e8f0', borderRadius: 10, padding: '14px 16px' }}>
                  <div style={{ fontSize: 11, fontWeight: 700, color: '#64748b', textTransform: 'uppercase' }}>
                    Before (Stock Engine)
                  </div>
                  <div style={{ fontSize: 24, fontWeight: 800, color: '#334155', marginTop: 4 }} data-testid="optimize-before-toks">
                    {bestResult.beforeTokS.toFixed(1)} <span style={{ fontSize: 13, fontWeight: 600 }}>tok/s</span>
                  </div>
                  <div style={{ fontSize: 11, color: '#64748b', marginTop: 2 }}>Baseline measurement</div>
                </div>

                <div style={{ background: '#ecfdf5', border: '1px solid #a7f3d0', borderRadius: 10, padding: '14px 16px' }}>
                  <div style={{ fontSize: 11, fontWeight: 700, color: '#047857', textTransform: 'uppercase' }}>
                    After (Optimized)
                  </div>
                  <div style={{ fontSize: 24, fontWeight: 800, color: '#065f46', marginTop: 4 }} data-testid="optimize-after-toks">
                    {bestResult.afterTokS.toFixed(1)} <span style={{ fontSize: 13, fontWeight: 600 }}>tok/s</span>
                  </div>
                  <div style={{ fontSize: 11, color: '#047857', marginTop: 2 }}>{bestResult.modelLabel}</div>
                </div>

                <div style={{ background: '#eff6ff', border: '1px solid #bfdbfe', borderRadius: 10, padding: '14px 16px' }}>
                  <div style={{ fontSize: 11, fontWeight: 700, color: '#1d4ed8', textTransform: 'uppercase' }}>
                    Verified Speedup
                  </div>
                  <div style={{ fontSize: 24, fontWeight: 800, color: '#1e3a8a', marginTop: 4 }} data-testid="optimize-speedup-x">
                    {bestResult.speedupX.toFixed(2)}×
                  </div>
                  <div style={{ fontSize: 11, color: '#1d4ed8', marginTop: 2, display: 'inline-flex', alignItems: 'center', gap: 4 }}>
                    <Cpu size={11} aria-hidden />
                    <span>{bestResult.hardwareLabel}</span>
                  </div>
                </div>
              </div>

              {recentImprovements.length > 1 && (
                <div
                  data-testid="optimize-recent-improvements"
                  style={{
                    marginTop: 12,
                    border: '1px solid #e2e8f0',
                    borderRadius: 10,
                    background: '#f8fafc',
                    padding: '10px 14px',
                  }}
                >
                  <div style={{ fontSize: 11, fontWeight: 700, color: '#475569', textTransform: 'uppercase', marginBottom: 6 }}>
                    Recent Measured Improvements
                  </div>
                  <div style={{ display: 'flex', flexDirection: 'column', gap: 6 }}>
                    {recentImprovements.map((row, idx) => (
                      <div
                        key={`${row.modelLabel}-${row.updatedAtIso ?? idx}`}
                        style={{
                          display: 'flex',
                          alignItems: 'center',
                          justifyContent: 'space-between',
                          flexWrap: 'wrap',
                          gap: 8,
                          fontSize: 12,
                          color: '#0f172a',
                          paddingTop: idx > 0 ? 6 : 0,
                          borderTop: idx > 0 ? '1px solid #e2e8f0' : 'none',
                        }}
                      >
                        <span style={{ fontWeight: 700 }}>{row.modelLabel}</span>
                        <span style={{ color: '#475569' }}>
                          {row.beforeTokS.toFixed(1)} → <strong style={{ color: '#065f46' }}>{row.afterTokS.toFixed(1)} tok/s</strong>
                        </span>
                        <span className="ck-pill ck-pill-l2" style={{ fontSize: 10.5 }}>
                          {row.speedupX.toFixed(2)}× {row.parityVerified ? '· Parity Verified' : ''}
                        </span>
                      </div>
                    ))}
                  </div>
                </div>
              )}
            </>
          )}

          <div
            style={{
              marginTop: 14,
              paddingTop: 12,
              borderTop: '1px solid #e2e8f0',
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
              flexWrap: 'wrap',
              gap: 8,
            }}
          >
            <span style={{ fontSize: 11.5, color: '#64748b' }}>
              Need full Roofline charts, TaskGraph verification, or Lab custody logs?
            </span>
            <button
              type="button"
              className="ck-btn ck-btn-ghost"
              onClick={onOpenDevCockpit}
              data-testid="optimize-footer-dev-cockpit-link"
              style={{ fontWeight: 700, color: '#2563eb' }}
            >
              <span>Open Developer Cockpit →</span>
            </button>
          </div>
        </section>
      </main>

      <ConnectLabModal
        open={connectLabOpen}
        currentLabStatus={snapshot?.loops.lab.status ?? null}
        onClose={() => setConnectLabOpen(false)}
        onSaved={(summary) => {
          showToast(summary);
          void refresh();
        }}
      />
      {toast && <div className="ck-toast">{toast}</div>}
    </div>
  );
}
