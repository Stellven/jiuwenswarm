import type { KernelProfile } from './cockpitApi';

export function KernelProfileCard({ profile, peakBandwidth }: { profile: KernelProfile; peakBandwidth: number }) {
  const operations = new Map<string, number>();
  for (const kernel of profile.top_kernels) {
    operations.set(kernel.op_type, (operations.get(kernel.op_type) ?? 0) + kernel.pct_of_decode);
  }
  const top = [...operations.entries()].sort((a, b) => b[1] - a[1]).slice(0, 5);
  const achieved = profile.achieved_gbps;
  const hasCounters = profile.provenance?.dram_source === 'ncu_counters';

  return (
    <section className="ck-card ck-kernel-profile" data-testid="factory-runs-kernel-profile">
      <div className="ck-card-title">
        <span>Kernel Profile &amp; Roofline Calibration</span>
        <span className="ck-pill ck-pill-l2 ck-mono">{profile.profiler_tier}</span>
      </div>
      <div className="ck-kernel-profile-grid">
        <div>
          <div className="ck-kernel-bandwidth">{achieved === null ? 'Unavailable' : `${achieved.toFixed(1)} GB/s`}</div>
          <div className="ck-kernel-meta">
            {peakBandwidth} GB/s reference peak
            {achieved !== null && (hasCounters ? ' · Historical measured DRAM counters' : ' · Modeled bytes × measured decode')}
          </div>
          <div className="ck-kernel-meta">Bottleneck · <strong>{profile.bottleneck_class.replaceAll('_', ' ')}</strong></div>
          {profile.recorded_at && (
            <div className="ck-kernel-meta">
              {new Date(profile.recorded_at).toLocaleString(undefined, { timeZone: 'UTC' })} UTC
            </div>
          )}
          {profile.source && <div className="ck-kernel-meta">{profile.source}</div>}
        </div>
        <div>
          <div className="ck-kernel-heading">Top CUDA ops · decode time</div>
          <ul className="ck-kernel-ops">
            {top.map(([op, percent]) => (
              <li key={op} className="ck-mono">
                <span>{op}</span>
                <span className="ck-kernel-bar" aria-hidden><span style={{ width: `${Math.min(percent, 100)}%` }} /></span>
                <strong>{percent.toFixed(1)}%</strong>
              </li>
            ))}
          </ul>
        </div>
        <div>
          <div className="ck-kernel-heading">Recommended CC targets</div>
          {profile.recommended_cc_targets.length > 0 ? (
            <ul className="ck-kernel-targets">
              {profile.recommended_cc_targets.map(({ cc_id, slot }) => <li key={`${cc_id}:${slot}`} className="ck-mono">{cc_id}</li>)}
            </ul>
          ) : <span className="ck-kernel-meta">No targets in the profile</span>}
        </div>
      </div>
    </section>
  );
}
