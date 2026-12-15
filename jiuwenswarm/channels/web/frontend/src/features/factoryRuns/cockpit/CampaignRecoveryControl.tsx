import { useEffect, useRef, useState } from 'react';
import { cockpitApi, type CampaignRecovery } from './cockpitApi';

const receiptLabels: Record<string, string> = {
  accepted: 'Host accepted the recovery request',
  reconciliation_required: 'Recovery needs operator reconciliation',
  pause_released: 'Host released the exact Factory pause',
  completed: 'Original campaign completed',
  stopped_gracefully: 'Original campaign stopped after the current iteration',
  release_failed: 'The host could not verify the pause release',
  continuation_failed: 'The host reported a continuation failure',
  continuation_blocked: 'The host reported a blocked continuation',
};

export function CampaignRecoveryControl() {
  const [status, setStatus] = useState<CampaignRecovery>();
  const [preview, setPreview] = useState<CampaignRecovery>();
  const [message, setMessage] = useState('');
  const [busy, setBusy] = useState(false);
  const pending = useRef(false);
  const revision = useRef(0);

  useEffect(() => {
    const controller = new AbortController();
    const refresh = async () => {
      if (pending.current) return;
      const version = revision.current;
      try {
        const result = await cockpitApi.campaignRecoveryStatus(controller.signal);
        if (!controller.signal.aborted && version === revision.current) setStatus(result);
      } catch {
        // The action response reports any error from an explicit operator request.
      }
    };
    void refresh();
    const interval = window.setInterval(() => void refresh(), 3000);
    return () => {
      controller.abort();
      window.clearInterval(interval);
    };
  }, []);

  useEffect(() => {
    if (!preview?.expires_at) return;
    const timer = window.setTimeout(
      () => {
        setPreview(undefined);
        setMessage('The preview expired. Preview the current pause again.');
      },
      Math.max(0, preview.expires_at * 1000 - Date.now()),
    );
    return () => window.clearTimeout(timer);
  }, [preview]);

  async function request(confirmation?: string) {
    if (pending.current) return;
    pending.current = true;
    revision.current++;
    setBusy(true);
    setMessage('');
    setPreview(undefined);
    try {
      const result = await cockpitApi.requestCampaignRecovery(confirmation);
      if (result.status === 'preview') {
        setPreview(result);
      } else {
        setStatus(result);
      }
    } catch (error) {
      setMessage(error instanceof Error ? error.message : 'The host response could not be read.');
    } finally {
      pending.current = false;
      setBusy(false);
    }
  }

  if (!status?.campaign_id) return null;
  const checkpoint = status.receipt_id ? status : preview;
  return (
    <section className="ck-card" aria-label="Campaign recovery" data-testid="factory-runs-campaign-recovery">
      <h3>Resume original campaign</h3>
      <p>
        {status.campaign_id} · Iteration {status.iteration} · {status.protocol}
      </p>
      {status.status === 'unavailable' && <p>The pinned recovery runtime is unavailable.</p>}
      {status.status === 'ready' && !preview && (
        <button
          type="button"
          className="ck-btn"
          disabled={busy}
          data-testid="factory-runs-campaign-recovery-preview"
          onClick={() => void request()}
        >
          Preview current pause
        </button>
      )}
      {checkpoint && (
        <dl>
          <dt>Original Factory task</dt>
          <dd>{checkpoint.task_id}</dd>
          <dt>Wave</dt>
          <dd>{checkpoint.wave_id}</dd>
          <dt>Native pause</dt>
          <dd className="ck-mono">{checkpoint.pause_id}</dd>
          <dt>Checkpoint</dt>
          <dd className="ck-mono" style={{ overflowWrap: 'anywhere' }}>
            {checkpoint.checkpoint}
          </dd>
          {checkpoint.previous_recovery_receipt && (
            <>
              <dt>First host receipt</dt>
              <dd className="ck-mono" style={{ overflowWrap: 'anywhere' }}>
                {checkpoint.previous_recovery_receipt}
              </dd>
              <dt>Exhausted reviewer check</dt>
              <dd className="ck-mono" style={{ overflowWrap: 'anywhere' }}>
                {checkpoint.repair_check_id}
              </dd>
            </>
          )}
          {checkpoint.receipt_id && (
            <>
              <dt>Host receipt</dt>
              <dd className="ck-mono" style={{ overflowWrap: 'anywhere' }}>
                {checkpoint.receipt_id}
              </dd>
              {checkpoint.release_id && (
                <>
                  <dt>Native release</dt>
                  <dd className="ck-mono">{checkpoint.release_id}</dd>
                </>
              )}
            </>
          )}
        </dl>
      )}
      {preview && !status.receipt_id && (
        <>
          <p>
            Scope · {preview.iterations} iterations × {preview.deliveries_per_iteration} deliveries
          </p>
          {preview.dry_run ? (
            <p>This recovery service is in preview-only mode.</p>
          ) : (
            <button
              type="button"
              className="ck-btn ck-btn-l2"
              disabled={busy || !preview.confirmation}
              data-testid="factory-runs-campaign-recovery-confirm"
              onClick={() => void request(preview.confirmation)}
            >
              Resume this checkpoint
            </button>
          )}
        </>
      )}
      {status.receipt_id && (
        <p role="status" data-testid="factory-runs-campaign-recovery-status">
          {receiptLabels[status.status] ?? status.status}
          {status.detail && ` · ${status.detail}`}
          {status.continuation && ` · ${status.continuation}`}
          {status.code === 'expired' && ' · The preview expired before the native pause was released.'}
        </p>
      )}
      {message && <p role="alert">{message}</p>}
    </section>
  );
}
