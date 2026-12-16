import assert from 'node:assert/strict';
import test from 'node:test';

import {
  extractArmComparisonRows,
  filterLabRequests,
  isLabRequestBlocked,
  labQueueSummary,
} from '../node_modules/.cache/cockpit-day3/cockpit/cockpitModel.mjs';

test('queue depth requires a device queue even when the Lab gateway is live', () => {
  const snapshot = (queue, depth) => ({
    loops: { lab: { queue, gateway_capabilities: { queue: true, requests: false } } },
    kpi: { lab: { status: 'live', queue_depth: depth } },
  });
  const unavailable = { available: false, label: 'Queue unavailable' };
  assert.deepEqual(labQueueSummary(null), unavailable);
  for (const queue of [undefined, { deliveries: [] }, { devices: [] }, { shared_pending: 0 }]) {
    assert.deepEqual(labQueueSummary(snapshot(queue, 0)), unavailable);
    assert.deepEqual(labQueueSummary(snapshot(queue, 2)), unavailable);
  }
  const empty = { devices: [], shared_pending: 0 };
  for (const depth of [undefined, null, -1, 1.5, '2']) {
    assert.deepEqual(labQueueSummary(snapshot(empty, depth)), unavailable);
  }
  assert.deepEqual(labQueueSummary(snapshot(empty, 0)), { available: true, label: 'Queue 0' });
});

test('filterLabRequests and isLabRequestBlocked classify active, reported, and blocked Lab runs accurately', () => {
  const requests = [
    { request_id: 'req-active', state: 'running', valid: null, admission_ok: true },
    { request_id: 'req-pass', state: 'reported', valid: true, admission_ok: true, verdict: 'pass' },
    { request_id: 'req-guard', state: 'reported', valid: false, admission_ok: true, verdict: 'blocked' },
    { request_id: 'req-admit-fail', state: 'accepted', valid: null, admission_ok: false },
    { request_id: 'req-failed', state: 'failed', valid: null, admission_ok: null },
  ];

  assert.equal(isLabRequestBlocked(requests[0]), false);
  assert.equal(isLabRequestBlocked(requests[1]), false);
  assert.equal(isLabRequestBlocked(requests[2]), true);
  assert.equal(isLabRequestBlocked(requests[3]), true);
  assert.equal(isLabRequestBlocked(requests[4]), true);

  assert.equal(filterLabRequests(requests, 'all').length, 5);
  assert.deepEqual(
    filterLabRequests(requests, 'active').map((r) => r.request_id),
    ['req-active', 'req-admit-fail'],
  );
  assert.deepEqual(
    filterLabRequests(requests, 'reported').map((r) => r.request_id),
    ['req-pass'],
  );
  assert.deepEqual(
    filterLabRequests(requests, 'blocked').map((r) => r.request_id),
    ['req-guard', 'req-admit-fail', 'req-failed'],
  );
});

test('extractArmComparisonRows produces Reference vs Candidate rows and preserves honest unmeasured blanks', () => {
  const req = {
    request_id: 'labreq-1111',
    state: 'reported',
    valid: false,
    metrics: {
      'reference:decode_tokens_per_second': 33.4,
      'reference:client_ttft_ms': 210,
      'reference:sampled_peak_memory_bytes': 106.1 * 1024 ** 3,
      'reference:p99_tail_latency_ms': 31.2,
    },
  };
  const point = {
    measured: true,
    guard_passed: false,
    dimensions: {
      decode: { pct: 88.0, raw_display: '48.2 tok/s', delta: '+44.3%', measured: true, guard_failed: false },
      ttft: { pct: 83.0, raw_display: '123 ms', delta: '-41.4%', measured: true, guard_failed: false },
      mem: { pct: 42.0, raw_display: '114.2 GiB (OVER 108G)', delta: 'OVER 108G', measured: true, guard_failed: true },
      quality: { pct: null, raw_display: 'N/A (unmeasured)', delta: null, measured: false, guard_failed: false },
      p99: { pct: 74.0, raw_display: '19.6 ms', delta: '-37.2%', measured: true, guard_failed: false },
    },
  };

  const rows = extractArmComparisonRows(req, point);
  assert.equal(rows.length, 5);

  const byKey = Object.fromEntries(rows.map((r) => [r.key, r]));
  assert.equal(byKey.decode.referenceDisplay, '33.4 tok/s');
  assert.equal(byKey.decode.candidateDisplay, '48.2 tok/s (+44.3%)');
  assert.equal(byKey.decode.verdictTone, 'pass');

  assert.equal(byKey.mem.referenceDisplay, '106.1 GiB');
  assert.equal(byKey.mem.guardFailed, true);
  assert.equal(byKey.mem.verdictLabel, 'guard fail');
  assert.equal(byKey.mem.verdictTone, 'fail');

  assert.equal(byKey.quality.measured, false);
  assert.equal(byKey.quality.candidateDisplay, 'N/A (unmeasured)');
  assert.equal(byKey.quality.verdictLabel, 'unmeasured');
  assert.equal(byKey.quality.verdictTone, 'muted');

  assert.equal(byKey.p99.verdictLabel, 'RSI diag');
  assert.equal(byKey.p99.verdictTone, 'warn');
});
