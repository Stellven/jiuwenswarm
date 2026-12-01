import test from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { loadProfile, validateProfile, readConfig, parseConfig } from '../profiles/index.js';

test('runtime preserves all proposed starter values and adds explicit execution bounds', () => {
  const starter = readConfig(new URL('../../profiles/starter-profile.yaml', import.meta.url));
  const runtime = loadProfile();
  function check(source, target) {
    for (const [key, value] of Object.entries(source)) {
      if (value && typeof value === 'object' && !Array.isArray(value)) check(value, target[key]);
      else assert.deepEqual(target[key], value, key);
    }
  }
  check(starter, runtime);
  assert.equal(runtime.attestation.maxAgeMs, null);
  assert.equal(runtime.open_decisions.scoring_extensions, 'unresolved');
});

test('missing thresholds fail and the starter is deliberately not a complete runtime profile', () => {
  const profile = loadProfile();
  delete profile.opportunity.min_runs;
  assert.throws(() => validateProfile(profile), { code: 'INVALID_PROFILE' });
  assert.throws(() => validateProfile(readConfig(new URL('../../profiles/starter-profile.yaml', import.meta.url))), { code: 'INVALID_PROFILE' });
});

test('safe configuration supports human budget YAML without implicit dates or placeholder values', () => {
  const budget = parseConfig('id: budget/one\nexpires_at: 2027-01-01T00:00:00Z\ntokens: 100\nhidden_loop_queries:\n  per_session: 2\n  lifetime: 10\nspent: {tokens: 0, model_calls: 0}\n');
  assert.equal(budget.hidden_loop_queries.per_session, 2);
  assert.equal(typeof budget.expires_at, 'string');
  assert.equal(budget.spent.tokens, 0);
  for (const invalid of ['tokens: <count>', 'tokens: 10\ntokens: 20', '__proto__: x', 'x: !!js/function test', 'x: &secret 10', 'x: *secret']) {
    assert.throws(() => parseConfig(invalid), { code: 'INVALID_PROFILE' });
  }
  assert.throws(() => parseConfig('{"__proto__":{}}'), { code: 'INVALID_PROFILE' });
});

test('all 33 open questions have a decision-register owner or configuration entry', () => {
  const decisions = readFileSync(new URL('../../DECISIONS.md', import.meta.url), 'utf8');
  for (let question = 1; question <= 33; question++) assert.match(decisions, new RegExp('\\| ' + question + ' \\| [^|]+ \\|'));
});
