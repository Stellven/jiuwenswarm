import type { ContinuousRunsPayload, WaveAttempt } from './cockpitApi';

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
              {campaign.campaign_id}
              {campaign.target_profile && ` · ${campaign.target_profile}`}
              {active && ' · Active campaign'}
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
                    Iteration {attempt.iteration} · {attempt.source === 'archive' ? 'Archive' : 'Recorded'}
                    <div className="ck-mono">{attempt.attempt_id}</div>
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
                    {attempt.reason}
                    {attempt.exit_code != null && <div>Exit code {attempt.exit_code}</div>}
                    {attempt.error_id && <div className="ck-mono">Error ID {attempt.error_id}</div>}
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
