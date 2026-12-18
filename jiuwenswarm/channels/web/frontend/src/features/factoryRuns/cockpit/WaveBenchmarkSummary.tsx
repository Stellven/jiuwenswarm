import { cockpitApi, type CdrWaveSummary } from './cockpitApi';

const rate = (value: number | null) => value === null ? 'Unavailable' : `${value.toFixed(2)} tok/s`;

/** Only the selected wave's verified Lab report and winner's own trace. */
export function WaveBenchmarkSummary({ wave }: { wave: CdrWaveSummary | null }) {
  if (!wave?.sweep || !wave.best_candidate_id) return null;
  const { sweep } = wave;
  const winner = wave.candidates.find((row) => row.id === wave.best_candidate_id && row.eligible && row.parity);
  if (!winner) return null;
  const profile = winner.kernel_profile;
  const timings = profile?.source === 'nsys' ? profile.top_kernels : [];
  const metrics = [
    ['Stock', rate(wave.stock_baseline_decode)],
    ['Winner', rate(winner.decode_tok_s)],
    ['Paired Lab', `${sweep.elapsed_s.toFixed(2)} s`],
    ['Whole wave', `${sweep.wave_elapsed_s.toFixed(2)} s`],
    ['Measured / requested', `${sweep.measured} / ${sweep.requested}`],
    ['Tier 1 exact / measured', `${sweep.exact} / ${sweep.measured}`],
    ['Tier 2 certified', String(sweep.certified)],
  ];
  return (
    <section className="ck-card" data-testid="paired-lab-summary" aria-label="Paired Lab measurements">
      <div className="ck-card-title" style={{ flexWrap: 'wrap', gap: 6 }}>
        <span>Dual-GPU measurements · {sweep.resident ? 'Resident' : 'Cold start'}</span>
        <a className="ck-src-btn ck-src-btn-l2" title={sweep.report_sha256}
          href={cockpitApi.waveArtifactUrl(wave.wave_id, 'lab-report.json')} target="_blank" rel="noreferrer">
          lab-report.json · {sweep.report_sha256.slice(0, 12)}
        </a>
      </div>
      <div className="ck-muted ck-mono" style={{ overflowWrap: 'anywhere' }}>{winner.id} · {winner.quant}</div>
      <dl style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(138px, 1fr))', gap: 10 }}>
        {metrics.map(([label, value]) => (
          <div key={label}>
            <dt className="ck-muted">{label}</dt>
            <dd className="ck-mono" style={{ margin: '3px 0', fontWeight: 650 }}>{value}</dd>
          </div>
        ))}
      </dl>
      {sweep.profiling && !profile && <p className="ck-muted">No verified Nsight trace for this winner.</p>}
      {profile && (
        <div data-testid="paired-lab-profiling">
          {timings.length > 0 ? (
            <>
              <strong>Nsight Systems · winner decode</strong>
              {timings.slice(0, 3).map((row) => (
                <div key={row.name} className="ck-mono" style={{ display: 'flex', gap: 12, marginTop: 4 }}>
                  <span title={row.name} style={{ flex: 1, overflow: 'hidden', whiteSpace: 'nowrap', textOverflow: 'ellipsis' }}>
                    {row.name}
                  </span>
                  <span>{row.us_per_tok != null && `${row.us_per_tok.toFixed(2)} µs/token · `}{row.pct_of_decode.toFixed(1)}%</span>
                </div>
              ))}
            </>
          ) : <span>Nsight Systems timings unavailable · {(profile.timing_reason ?? profile.status).replaceAll('_', ' ')}</span>}
          {profile.counters !== 'not_requested' && (
            <p className="ck-muted" data-testid="paired-lab-counters">
              {profile.counter_reason === 'counter_permission_denied'
                ? 'Nsight Compute counters unavailable. The GPU driver restricts access to administrators.'
                : `Nsight Compute counters · ${profile.counters}${profile.counter_reason ? ' · ' + profile.counter_reason.replaceAll('_', ' ') : ''}`}
            </p>
          )}
        </div>
      )}
    </section>
  );
}
