import assert from 'node:assert/strict';
import test from 'node:test';
import { createElement } from 'react';
import { renderToStaticMarkup } from 'react-dom/server';
import { WaveBenchmarkSummary } from '../node_modules/.cache/paired-lab.mjs';

const winner = {
  id: 'candidate-b', eligible: true, parity: true, quant: 'Q4_K_M', decode_tok_s: 315.25,
  kernel_profile: {
    source: 'nsys', status: 'partial', counters: 'unavailable', counter_reason: 'counter_permission_denied',
    top_kernels: [{ name: 'decode_kernel', us_per_tok: 38.9, pct_of_decode: 1.2 }],
  },
};
const wave = {
  wave_id: 'test-wave', best_candidate_id: winner.id, stock_baseline_decode: 280,
  candidates: [{ ...winner, id: 'candidate-a', decode_tok_s: 999 }, winner],
  sweep: {
    elapsed_s: 41.5, wave_elapsed_s: 133.25, resident: true, requested: 8, measured: 6, exact: 5,
    certified: 2, profiling: true, report_sha256: 'ab'.repeat(32),
  },
};
const render = (data) => renderToStaticMarkup(createElement(WaveBenchmarkSummary, { wave: data }));

test('the selected winner shows paired rates, actual coverage, clocks and the pinned report', () => {
  const html = render(wave);
  for (const text of ['315.25 tok/s', '280.00 tok/s', '41.50 s', '133.25 s', '6 / 8', '5 / 6',
    'test-wave/artifact/lab-report.json', wave.sweep.report_sha256, '38.90 µs/token', 'restricts access to administrators']) {
    assert.ok(html.includes(text), text);
  }
  assert.doesNotMatch(html, /999\.00|candidate-a/);
});

test('unverified waves, ineligible results and missing traces cannot borrow another result', () => {
  assert.equal(render(null), '');
  assert.equal(render({ ...wave, sweep: undefined }), '');
  for (const change of [{ parity: false }, { eligible: false }, { id: 'wrong' }]) {
    assert.equal(render({ ...wave, candidates: [{ ...winner, ...change }] }), '');
  }
  const missing = { ...wave, candidates: [{ ...winner, kernel_profile: undefined }] };
  assert.match(render(missing), /No verified Nsight trace/);
  assert.doesNotMatch(render({ ...missing, sweep: { ...wave.sweep, profiling: false } }), /Nsight/);
});
