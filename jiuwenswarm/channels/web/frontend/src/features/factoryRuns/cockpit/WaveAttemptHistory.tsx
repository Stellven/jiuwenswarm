import type { ContinuousRunsPayload, WaveAttempt } from './cockpitApi';
import { describeWaveErrorRemediation, formatHumanCampaignLabel } from './cockpitModel';
import { CopyableIdBadge } from './CopyableIdBadge';

function AttemptOutcome({ attempt }: { attempt: WaveAttempt }) {
  if (attempt.terminal && attempt.status === 'failed') return <span className="ck-pill ck-pill-danger">Failed</span>;
  if (attempt.terminal && attempt.status === 'completed') return <span className="ck-pill ck-pill-l2">Completed</span>;
  if (attempt.status === 'running') return <span className="ck-pill ck-pill-l1">Running</span>;
  if (attempt.status === 'awaiting_lifecycle') {
    return <span className="ck-pill ck-pill-muted">Waiting for an eligible release</span>;
  }
  return (
    <>
      <span className="ck-pill ck-pill-muted">
        {attempt.status === 'superseded' ? 'Superseded' : attempt.status === 'abandoned' ? 'Abandoned' : 'Incomplete'}
      </span>
      <div>No verified wave result</div>
    </>
  );
}

export function WaveAttemptHistory({ runs }: { runs?: ContinuousRunsPayload }) {
  const groups = (runs?.campaigns ?? []).flatMap((campaign) => {
    const attempts = campaign.wave_attempts?.filter((attempt) => attempt.campaign_id === campaign.campaign_id);
    const active = campaign.campaign_id === runs?.active_campaign_id &&
      (campaign.status === 'running' || campaign.status === 'stopping_after_current');
    return attempts?.length ? [{ campaign, attempts, active }] : [];
  });
  if (!groups.length) return null;
  groups.sort((a, b) => Number(b.active) - Number(a.active));

  return (
    <details className="ck-card" data-testid="factory-runs-wave-history">
      <summary
        data-testid="factory-runs-wave-history-toggle"
        style={{ cursor: 'pointer', fontSize: 13, fontWeight: 700 }}
      >
        Wave attempt history · {groups.reduce((count, group) => count + group.attempts.length, 0)}
      </summary>
      <div style={{ maxHeight: 380, overflow: 'auto' }}>
        {groups.map(({ campaign, attempts, active }) => (
          <table
            key={campaign.campaign_id}
            className="ck-table"
            style={{ tableLayout: 'fixed', minWidth: 760 }}
            data-testid="factory-runs-wave-history-campaign"
            data-variant={campaign.campaign_id}
          >
            <caption style={{ textAlign: 'left', padding: '12px 0 6px', fontWeight: 700 }}>
              <span style={{ display: 'inline-flex', alignItems: 'center', gap: 6, flexWrap: 'wrap' }}>
                <span>{formatHumanCampaignLabel(campaign)}</span>
                {active && <span className="ck-pill ck-pill-l1" style={{ fontSize: 9.5 }}>Active campaign</span>}
                <CopyableIdBadge value={campaign.campaign_id} maxChars={18} />
              </span>
            </caption>
            <thead>
              <tr>
                <th style={{ width: '23%' }}>Iteration / Attempt</th>
                <th style={{ width: '10%' }}>Stage</th>
                <th style={{ width: '17%' }}>Outcome</th>
                <th>Details</th>
                <th style={{ width: '23%' }}>Timing</th>
              </tr>
            </thead>
            <tbody>
              {attempts.map((attempt) => (
                <tr
                  key={`${attempt.wave_id}:${attempt.attempt_id}`}
                  data-testid="factory-runs-wave-attempt"
                  data-variant={attempt.attempt_id}
                  style={{ overflowWrap: 'anywhere' }}
                >
                  <td>
                    <div style={{ fontWeight: 600, color: '#0f172a' }}>
                      Iteration {attempt.iteration} · {attempt.source === 'archive' ? 'Archive' : 'Recorded'}
                    </div>
                    <div style={{ marginTop: 3 }}>
                      <CopyableIdBadge value={attempt.attempt_id} maxChars={18} />
                    </div>
                  </td>
                  <td>
                    <div style={{ textTransform: 'capitalize' }}>{attempt.stage}</div>
                    {attempt.stage_status && <small>Last state · {attempt.stage_status}</small>}
                  </td>
                  <td>
                    <AttemptOutcome attempt={attempt} />
                  </td>
                  <td>
                    {!attempt.reason && attempt.exit_code == null && !attempt.error_id && '—'}
                    {attempt.reason && <div>{attempt.reason}</div>}
                    {(() => {
                      const hint = describeWaveErrorRemediation({
                        stage: attempt.stage,
                        errorId: attempt.error_id,
                        reason: attempt.reason,
                        exitCode: attempt.exit_code,
                      });
                      return hint ? (
                        <div style={{ fontSize: 10.8, color: '#92400e', background: '#fffbeb', border: '1px solid #fde68a', borderRadius: 6, padding: '4px 7px', marginTop: 4 }}>
                          {hint}
                        </div>
                      ) : null;
                    })()}
                    {attempt.exit_code != null && <div className="ck-mono" style={{ fontSize: 10.2, color: '#64748b', marginTop: 2 }}>Exit code {attempt.exit_code}</div>}
                    {attempt.error_id && <div style={{ marginTop: 3 }}><CopyableIdBadge value={attempt.error_id} prefix="err" maxChars={20} /></div>}
                  </td>
                  <td>
                    {attempt.started_at == null && attempt.finished_at == null && '—'}
                    {attempt.started_at != null && (
                      <div>Started {new Date(attempt.started_at * 1000).toLocaleString()}</div>
                    )}
                    {attempt.finished_at != null && (
                      <div>Ended {new Date(attempt.finished_at * 1000).toLocaleString()}</div>
                    )}
                  </td>
                </tr>
              ))}
            </tbody>
          </table>
        ))}
      </div>
    </details>
  );
}
