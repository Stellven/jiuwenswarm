import type { CockpitSnapshot } from './cockpitApi';
import { rsiPublishedEvidence, type RsiConnectionLabel } from './cockpitModel';

type RsiEvidenceSummaryProps = {
  rsi?: CockpitSnapshot['loops']['rsi'];
  connection: RsiConnectionLabel;
  refreshError: string | null;
  showRecords: boolean;
  onRefresh: () => Promise<void>;
};

const connectionHelp: Record<RsiConnectionLabel, string> = {
  Checking: 'Reading RSI status…',
  Synced: '',
  Offline:
    'Check your connection to the lab and confirm the RSI service is running. If the address changed, update RSI_COCKPIT_READ_URL to the Factory Cockpit address and restart Cockpit.',
  'Saved snapshot': 'The live RSI service is unreachable. Showing saved records. Check the lab connection and retry.',
  'Last snapshot': 'Cockpit could not refresh RSI. Showing the last snapshot received.',
  Paused: 'Automatic updates are paused. Resume polling for live RSI status.',
  Unavailable: 'RSI status is unavailable. Check the Cockpit connection and retry.',
};

export function RsiEvidenceSummary({ rsi, connection, refreshError, showRecords, onRefresh }: RsiEvidenceSummaryProps) {
  const { diagnoses, findings, diagnosesEmpty, admissionsEmpty } = rsiPublishedEvidence(rsi);
  const readable = rsi?.status === 'live' || rsi?.status === 'degraded_file_fallback';
  const empty = connection === 'Synced' && diagnosesEmpty && admissionsEmpty;
  const badgeClass = connection === 'Synced' ? 'ck-pill-l2' : 'ck-pill-muted';
  const reason = refreshError || rsi?.degraded_reason;
  return (
    <>
      <section className="ck-card ck-rsi-status" data-testid="factory-runs-rsi-status" data-variant={connection}>
        <div className="ck-card-title">
          <h2>RSI activity</h2>
          <span className={`ck-pill ${badgeClass}`} role="status">
            {connection}
          </span>
        </div>
        {connectionHelp[connection] && <p>{connectionHelp[connection]}</p>}
        {reason && <p className="ck-rsi-note">{reason}</p>}
        {empty && <p data-testid="factory-runs-rsi-empty">No published diagnoses or cross-run findings yet.</p>}
        {connection !== 'Synced' && connection !== 'Checking' && (
          <button
            type="button"
            className="ck-btn ck-btn-ghost"
            onClick={() => void onRefresh()}
            data-testid="factory-runs-rsi-retry"
          >
            Refresh RSI status
          </button>
        )}
      </section>
      {showRecords && readable && !empty && (
        <div className="ck-grid-2 ck-rsi-evidence">
          <section className="ck-card" data-testid="factory-runs-rsi-diagnoses">
            <h3 className="ck-card-title">
              Recorded diagnoses <span>{diagnoses.length || ''}</span>
            </h3>
            {diagnoses.length ? (
              <ul className="ck-rsi-records" aria-label="Recorded diagnoses" tabIndex={0}>
                {diagnoses.map((row, index) => (
                  <li
                    key={row.key || index}
                    data-testid="factory-runs-rsi-diagnosis"
                    data-variant={row.key || row.run || index}
                  >
                    <p>{row.text}</p>
                    <small>
                      {row.run && (
                        <>
                          Run <code>{row.run}</code>
                        </>
                      )}
                      {row.run && row.status && ' · '}
                      {row.status}
                    </small>
                  </li>
                ))}
              </ul>
            ) : (
              <p>
                {diagnosesEmpty
                  ? 'No diagnoses published in this snapshot.'
                  : 'Diagnosis details are unavailable from this source.'}
              </p>
            )}
          </section>
          <section className="ck-card" data-testid="factory-runs-rsi-findings">
            <h3 className="ck-card-title">
              Cross-run findings <span>{findings.length || ''}</span>
            </h3>
            {findings.length ? (
              <ul className="ck-rsi-records" aria-label="Cross-run findings" tabIndex={0}>
                {findings.map((finding, index) => (
                  <li
                    key={finding.key || index}
                    data-testid="factory-runs-rsi-finding"
                    data-variant={finding.key || index}
                  >
                    {finding.change && (
                      <p>
                        <strong>{finding.change}</strong>
                      </p>
                    )}
                    {finding.result && <p>{finding.result}</p>}
                    <small>
                      Compared {finding.runs.length} runs · <code>{finding.runs.join(' · ')}</code>
                    </small>
                  </li>
                ))}
              </ul>
            ) : (
              <p>
                {admissionsEmpty
                  ? 'No cross-run findings published in this snapshot.'
                  : 'No comparison across identified runs is available from this source.'}
              </p>
            )}
          </section>
        </div>
      )}
    </>
  );
}
