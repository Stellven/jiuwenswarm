import assert from 'node:assert/strict';
import test from 'node:test';

import {
  cockpitHref,
  readFactoryEntry,
} from '../node_modules/.cache/cockpit-trackb/softwareFactoryNav.mjs';
import {
  buildTrackBArtifactPayload,
  computeCartridgeBarPcts,
  formatTrackBNavBadge,
  isTrackBRunActive,
  resolveDefaultTrackBApiBase,
} from '../node_modules/.cache/cockpit-trackb/cockpit/trackB/trackBApi.mjs';

test('softwareFactoryNav routes track_b parallel cockpit tab cleanly without disturbing existing loops', () => {
  assert.equal(cockpitHref('track_b'), '#factory/cockpit?loop=track_b');
  assert.deepEqual(readFactoryEntry('#factory/cockpit?loop=track_b'), {
    view: 'cockpit',
    loop: 'track_b',
  });
  assert.deepEqual(readFactoryEntry('#software-factory/cockpit?loop=track_b'), {
    view: 'cockpit',
    loop: 'track_b',
  });
  // Existing fallback behavior stays intact
  assert.deepEqual(readFactoryEntry('#factory/cockpit?loop=unknown'), {
    view: 'cockpit',
    loop: 'overview',
  });
});

test('resolveDefaultTrackBApiBase adapts cleanly between local :5175 and Tailnet 100.95.174.50:19210', () => {
  assert.equal(
    resolveDefaultTrackBApiBase({
      locationLike: { protocol: 'http:', hostname: '100.95.174.50' },
    }),
    'http://100.95.174.50:18400',
  );
  assert.equal(
    resolveDefaultTrackBApiBase({
      locationLike: { protocol: 'http:', hostname: '127.0.0.1' },
    }),
    'http://127.0.0.1:18400',
  );
  assert.equal(
    resolveDefaultTrackBApiBase({
      envBase: 'http://100.95.174.50:18400/',
      locationLike: { protocol: 'http:', hostname: '127.0.0.1' },
    }),
    'http://100.95.174.50:18400',
  );
  assert.equal(
    resolveDefaultTrackBApiBase({
      storedBase: 'http://10.0.0.5:18401/',
      locationLike: { protocol: 'http:', hostname: '127.0.0.1' },
    }),
    'http://10.0.0.5:18401',
  );
});

test('Track B nav badge and artifact payload mapping work cleanly offline and online', () => {
  assert.equal(isTrackBRunActive('running'), true);
  assert.equal(isTrackBRunActive('queued_ssh'), true);
  assert.equal(isTrackBRunActive('completed'), false);
  assert.equal(isTrackBRunActive('failed'), false);

  assert.deepEqual(formatTrackBNavBadge([], false), { text: undefined, alert: false });
  assert.deepEqual(formatTrackBNavBadge([], true), { text: 'Ready', alert: false });
  assert.deepEqual(
    formatTrackBNavBadge([{ status: 'running' }, { status: 'queued_ssh' }, { status: 'completed' }], true),
    { text: '2 Live', alert: false },
  );

  const payload = buildTrackBArtifactPayload({
    run_id: 'par1-11b653',
    filename: 'report.md',
    schema_id: 'text/markdown',
    sha256: 'abc123',
    size_bytes: 42,
    content: '# Report',
  });
  assert.equal(payload.kind, 'track_b_artifact');
  assert.equal(payload.filename, 'report.md');
  assert.equal(payload.sha256, 'sha256:abc123');

  const bars = computeCartridgeBarPcts(2640.77, 33.74, 4.62);
  assert.equal(bars.coldPct, 100);
  assert.ok(bars.warmPct >= 2 && bars.warmPct < 10);
  assert.ok(bars.restorePct >= 1 && bars.restorePct < 5);
  assert.deepEqual(computeCartridgeBarPcts(null, null, null), {
    coldPct: 0,
    warmPct: 0,
    restorePct: 0,
  });
});
