import assert from 'node:assert/strict';
import test from 'node:test';

import {
  accuracySummary,
  armLabel,
  engineRequestGroup,
  engineRequestLabel,
  ratios,
  reportArms,
  requestIndexFromSpeedSource,
  requestStateLabel,
} from '../src/features/factoryRuns/engineBenchModel.ts';

const row = (arm, prompt, state, path, record) => ({
  arm,
  request: { name: prompt, state },
  source: { path, record },
});

test('published cold cells use their load-local speed chronology even when p128 is omitted', () => {
  const run1 = [
    row('A', 'p512', 'cold', '/lab/5.speed.json', '/rows/3'),
    row('A', 'p2048', 'cold', '/lab/5.speed.json', '/rows/9'),
    row('AQB', 'p512', 'cold', '/lab/3.speed.json', '/rows/3'),
    row('AQB', 'p2048', 'cold', '/lab/3.speed.json', '/rows/9'),
  ];
  const run2 = [
    row('AQBC', 'p512', 'cold', '/lab/speed.json', '/rows/0'),
    row('AQB', 'p512', 'cold', '/lab/speed.json', '/rows/1'),
    row('AQB', 'p2048', 'cold', '/lab/speed.json', '/rows/6'),
    row('AQBC', 'p2048', 'cold', '/lab/speed.json', '/rows/7'),
  ];
  assert.deepEqual(run1.map(engineRequestLabel), Array(4).fill('After page drop'));
  assert.deepEqual(run2.map(engineRequestLabel), ['First request after start', ...Array(3).fill('After page drop')]);
  assert.deepEqual(run2.map(engineRequestGroup), ['startup', 'cold', 'cold', 'cold']);
  assert.equal(engineRequestLabel(row('A', 'p128', 'cold', '/lab/5.speed.json', '/rows/0')), 'First request after start');
});

test('sidecar or projected-row order cannot stand in for speed chronology', () => {
  assert.equal(requestIndexFromSpeedSource({ path: 'speed.json', record: '/rows/0' }), 0);
  assert.equal(requestIndexFromSpeedSource({ path: '/lab/3.ttft.json', record: '/rows/0' }), undefined);
  assert.equal(requestIndexFromSpeedSource({ path: '/lab/3.speed.json', record: '/cells/0' }), undefined);
  assert.equal(requestIndexFromSpeedSource({ path: '/lab/3.speed.json', record: 0 }), undefined);
  assert.equal(engineRequestLabel(row('AQBC', 'p512', 'cold', '/lab/3.ttft.json', '/rows/0')), 'Cold request');
  assert.equal(requestStateLabel('cold'), 'Cold request');
  assert.equal(requestStateLabel('warm', 0), 'Warm server');
});

const measured = (id, arm, role, ttft, extra = {}) => ({
  schema: 'engine-bench/1', id, kind: 'performance', run: 'final', arm, role,
  request: { name: 'p512', prompt_tokens: 512, state: 'warm' }, metrics: { ttft_ms: ttft, total_ms: ttft * 2 },
  corrected_verdict: { status: 'accepted', reasons: [] }, source: { path: 'speed.json' }, ...extra,
});

test('report arms and speedups come from the dataset roles, not from arm names', () => {
  const rows = [
    measured('base', 'A', 'baseline', 1000, { arm_title: 'A · reference' }),
    measured('cand', 'B', 'candidate', 500),
    measured('ctrl', 'C', 'control', 400),
    measured('other', 'X', undefined, 100),
    { ...measured('acc', 'B', 'candidate', 1), kind: 'accuracy' },
  ];
  assert.deepEqual(reportArms(rows).map((row) => row.id), ['base', 'cand']);
  const [speedup] = ratios(rows);
  assert.equal(ratios(rows).length, 1);
  assert.equal(speedup.candidate.id, 'cand');
  assert.equal(speedup.value, 2);
  assert.equal(armLabel(rows[0]), 'A · reference');
  // Without metadata every first-request row is shown, and nothing is compared.
  const plain = rows.map(({ role, arm_title, ...row }) => row);
  assert.deepEqual(reportArms(plain).map((row) => row.id), ['base', 'cand', 'ctrl', 'other']);
  assert.deepEqual(ratios(plain), []);
  assert.equal(accuracySummary(undefined, 250, 80, 79.5), 'Paired accuracy, 250 questions: 80.0% vs 79.5%');
});
