import { useEffect, useState } from 'react';
import { X } from 'lucide-react';
import { cockpitApi } from './cockpitApi';
import {
  buildOrchestrationModePayload,
  type RsiDeckModel,
} from './cockpitModel';

interface RsiGovernanceModalProps {
  open: boolean;
  model: RsiDeckModel;
  onClose: () => void;
  onRefresh: () => Promise<void>;
  onNotify?: (message: string) => void;
}

export function RsiGovernanceModal({
  open,
  model,
  onClose,
  onRefresh,
  onNotify,
}: RsiGovernanceModalProps) {
  const [allowance, setAllowance] = useState<number>(model.tokensTotal ?? 50000);
  const [days, setDays] = useState<1 | 7 | 30>(7);
  const [selectedMode, setSelectedMode] = useState<'Manual' | 'Autonomous'>(model.mode);
  const [busy, setBusy] = useState<boolean>(false);
  const [errMsg, setErrMsg] = useState<string | null>(null);

  useEffect(() => {
    if (!open) return;
    setAllowance(model.tokensTotal ?? 50000);
    setSelectedMode(model.mode);
    setErrMsg(null);
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') onClose();
    };
    window.addEventListener('keydown', onKeyDown);
    return () => window.removeEventListener('keydown', onKeyDown);
  }, [model.mode, model.tokensTotal, onClose, open]);

  if (!open) return null;

  const canControl = model.operatorConfigured && model.status === 'live';

  const submitControl = async (action: 'start' | 'mode', modeOverride?: 'Manual' | 'Autonomous') => {
    setBusy(true);
    setErrMsg(null);
    try {
      const targetMode = modeOverride ?? selectedMode;
      const payload = buildOrchestrationModePayload({
        action,
        mode: targetMode,
        modeVersion: model.modeVersion,
        tokens: allowance,
        days,
      });
      await cockpitApi.postRsiOrchestration(payload);
      await onRefresh();
      onNotify?.(
        action === 'start'
          ? `RSI started in ${targetMode} mode (${allowance.toLocaleString()} tokens / ${days}d)`
          : `Saved RSI governance settings (${targetMode} · ${allowance.toLocaleString()} tokens / ${days}d)`,
      );
      onClose();
    } catch (err) {
      const msg = err instanceof Error ? err.message : String(err);
      setErrMsg(msg);
    } finally {
      setBusy(false);
    }
  };

  return (
    <div
      className="ck-modal-backdrop"
      data-testid="rsi-governance-modal"
      role="dialog"
      aria-modal="true"
      aria-label="RSI Governance & Human Budget"
      onClick={(e) => {
        if (e.target === e.currentTarget) onClose();
      }}
    >
      <div className="ck-modal-card" style={{ maxWidth: 620 }}>
        <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: 12 }}>
          <div>
            <div style={{ fontSize: 11, fontWeight: 750, color: '#7c3aed', letterSpacing: '0.08em', textTransform: 'uppercase' }}>
              RSI GOVERNANCE CONTROLS
            </div>
            <h2 style={{ fontSize: 18, marginTop: 2, marginBottom: 0 }}>
              Orchestration Settings &amp; Human Budget
            </h2>
          </div>
          <button type="button" className="ck-btn ck-btn-ghost" onClick={onClose}>
            <X size={13} aria-hidden />
            <span>Close</span>
          </button>
        </div>

        <div className="ck-kv-row">
          <span>Autonomy &amp; Daemon State</span>
          <span className="ck-mono" style={{ fontWeight: 700 }}>
            {model.autonomyLevel} · {model.started ? 'Started' : 'Standby'} ({model.status})
          </span>
        </div>
        <div className="ck-kv-row">
          <span>Tokens Used / Allowance</span>
          <strong className="ck-mono">
            {model.tokensUsed !== null ? model.tokensUsed.toLocaleString() : '—'} /{' '}
            {model.tokensTotal !== null ? model.tokensTotal.toLocaleString() : '—'} tokens
          </strong>
        </div>
        <div className="ck-kv-row">
          <span>Operator Token Bound (Server-Side)</span>
          <span className={`ck-pill ${model.operatorConfigured ? 'ck-pill-l2' : 'ck-pill-amber'}`}>
            {model.operatorConfigured ? 'Configured (Zero-Leak Proxy)' : 'Not Configured (Read-Only)'}
          </span>
        </div>

        <div className="ck-grid-2" style={{ margin: '12px 0' }}>
          <div>
            <label
              htmlFor="ck-rsi-allowance"
              style={{ fontSize: 11.5, fontWeight: 700, color: '#334155', display: 'block', marginBottom: 5 }}
            >
              Codex Token Allowance
            </label>
            <input
              id="ck-rsi-allowance"
              type="number"
              min={0}
              step={1000}
              value={allowance}
              onChange={(e) => setAllowance(Number(e.target.value) || 0)}
              className="ck-mono"
              style={{
                width: '100%',
                padding: '8px 10px',
                border: '1px solid #cbd5e1',
                borderRadius: 8,
                fontSize: 12.5,
              }}
            />
          </div>
          <div>
            <label
              htmlFor="ck-rsi-days"
              style={{ fontSize: 11.5, fontWeight: 700, color: '#334155', display: 'block', marginBottom: 5 }}
            >
              Budget Period
            </label>
            <select
              id="ck-rsi-days"
              value={days}
              onChange={(e) => setDays(Number(e.target.value) as 1 | 7 | 30)}
              style={{
                width: '100%',
                padding: '8px 10px',
                border: '1px solid #cbd5e1',
                borderRadius: 8,
                fontSize: 12.5,
                background: '#ffffff',
              }}
            >
              <option value={1}>1 day</option>
              <option value={7}>7 days</option>
              <option value={30}>30 days</option>
            </select>
          </div>
        </div>

        <div style={{ margin: '12px 0' }}>
          <div style={{ fontSize: 11.5, fontWeight: 700, color: '#334155', marginBottom: 6 }}>
            Orchestration Mode
          </div>
          <div style={{ display: 'flex', gap: 10 }}>
            <button
              type="button"
              className={`ck-btn ${selectedMode === 'Manual' ? 'ck-btn-l3' : 'ck-btn-ghost'}`}
              style={{ flex: 1 }}
              onClick={() => setSelectedMode('Manual')}
            >
              Manual (Operator Approval Gate)
            </button>
            <button
              type="button"
              className={`ck-btn ${selectedMode === 'Autonomous' ? 'ck-btn-l2' : 'ck-btn-ghost'}`}
              style={{ flex: 1 }}
              onClick={() => setSelectedMode('Autonomous')}
            >
              Autonomous (Auto-Dispatch Within Budget)
            </button>
          </div>
        </div>

        {!canControl && (
          <div className="ck-banner-notice" style={{ marginTop: 8 }}>
            <span>
              Live operator controls require a running RSI Cockpit (<code>:19207</code>) and server-side{' '}
              <code>RSI_OPERATOR_TOKEN</code>.
            </span>
          </div>
        )}

        {errMsg && (
          <div className="ck-banner-notice" role="alert" style={{ marginTop: 8 }}>
            <span>{errMsg}</span>
          </div>
        )}

        <div style={{ display: 'flex', justifyContent: 'flex-end', gap: 8, marginTop: 16 }}>
          {!model.started && (
            <button
              type="button"
              className="ck-btn ck-btn-l2"
              disabled={busy || !canControl}
              onClick={() => void submitControl('start')}
              data-testid="rsi-modal-start-btn"
            >
              {busy ? 'Starting…' : 'Start RSI'}
            </button>
          )}
          <button
            type="button"
            className="ck-btn ck-btn-l3"
            disabled={busy || !canControl}
            onClick={() => void submitControl('mode')}
            data-testid="rsi-modal-save-btn"
          >
            {busy ? 'Saving…' : 'Save Mode & Budget'}
          </button>
        </div>
      </div>
    </div>
  );
}
