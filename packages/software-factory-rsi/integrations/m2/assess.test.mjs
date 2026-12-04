import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { mkdirSync, readFileSync, writeFileSync } from 'node:fs';
import { join } from 'node:path';
import test from 'node:test';
import { main } from '../../rsi/cli/index.js';
import { Controller } from '../../rsi/core/index.js';
import { Store } from '../../rsi/store/index.js';
import { reviewedCandidates } from '../../operations/observer_triage.mjs';
import { createTTFTFixture } from './test-support/ttft-fixture.mjs';

const decodeThroughput = {
  quantity:'decode_tokens_per_second', unit:'tokens/s', boundary:'server_decode_after_first_token',
  aggregation:'median', direction:'higher',
};

async function testAssessment(t, metric) {
  const fixture = await createTTFTFixture(t, {metric});
  const {directory, measurementMapping, developmentRunIds, reproduction} = fixture;
  const factory = join(directory, 'source'), workspace = join(directory, 'controller');
  mkdirSync(factory);
  const git = (...args) => execFileSync('git', args, {cwd:factory, encoding:'utf8', windowsHide:true}).trim();
  git('init', '-q');
  git('config', 'core.autocrlf', 'false');
  const file = join(factory, 'cc.md');
  writeFileSync(file, 'interface: sealed build\n');
  git('add', 'cc.md');
  const revision = git('-c','user.name=RSI test','-c','user.email=rsi@example.test',
    'commit-tree',git('write-tree'),'-m','Fixture');
  writeFileSync(file, 'interface: local edits\n');
  const budgetFile = join(directory, 'budget.json');
  writeFileSync(budgetFile, JSON.stringify({id:'budget/demo', expires_at:'2099-01-01T00:00:00Z',
    autonomy_level_ceiling:'A1', spark_time_h:2, tokens:1000, model_calls:10, improver_share:0.1,
    concurrent_sessions:1, hidden_loop_queries:{per_session:1,lifetime:2}}));
  const cli = async (command, ...args) => {
    let output;
    await main([command, '--workspace', workspace, ...args], {write:value => { output = value; }});
    return output;
  };
  const target = {kind:'cc', id:'engine', paths:['cc.md'], factory_revision:revision,
    target_ref:measurementMapping.measurements[0].target_ref, mandatory_checks:[{test_id:'output-parity', check:'output-match'}],
    headroom_minimum:0.1, reproduction};
  const costs = {tokens:100, model_calls:1, spark_time_h:0.1, hidden_loop_queries:0};
  const review = {schema:'software-factory-rsi/m2-opportunity-review/1', development_run_ids:developmentRunIds,
    mapping:measurementMapping, targets:[target], diagnosis_cost:costs, session_cost:costs};
  const assess = async () => {
    const reviewPath = join(directory, 'review.json');
    writeFileSync(reviewPath, JSON.stringify(review));
    return cli('assess', '--home', fixture.factoryHome, '--origin-home', fixture.originHome,
      '--observer-workspace', fixture.observerWorkspace, '--review', reviewPath,
      ...(fixture.python ? ['--python', fixture.python] : []));
  };
  assert.equal((await cli('init','--factory',factory)).status,'budget_required');
  assert.equal((await assess()).status,'needs_review');
  await cli('budget','--set',budgetFile);
  assert.equal((await assess()).status,'needs_review');
  await cli('refresh');
  const result = await assess();
  assert.equal(result.opportunities.length,1,JSON.stringify(result));
  const [first] = result.assessments;
  assert.deepEqual(Object.keys(first.opening).sort(), ['budget','headroom','parent_sound','recurrence','reproduction']);
  assert.ok(Object.values(first.opening).every(check => check.status === 'passed'));
  assert.equal(first.opening.headroom.value,0.5);
  assert.deepEqual((await assess()).opportunities,[first.ref]);
  const store = new Store(workspace);
  try {
    const inspected = store.resolve(first.inspection_ref).payload.content;
    assert.equal(inspected.source_evidence.citations[0].quote,'interface: sealed build');
    assert.equal(inspected.run_decision.status,'unavailable');
    const opened = store.resolve(first.ref);
    assert.equal(opened.payload.runs.length,3);
    assert.equal(opened.payload.tasks.length,2);
    assert.equal(store.resolve(first.opening.reproduction.evidence_ref).payload.content.measurement.evidence_ref.pointer,'/body/results/0');
    assert.equal(store.db.prepare("SELECT count(*) AS n FROM records WHERE id LIKE 'opened/%'").get().n,1);
  } finally { store.close(); }
  assert.equal(readFileSync(file,'utf8'),'interface: local edits\n');
  assert.deepEqual((await cli('status')).sessions,{});
  delete target.reproduction;
  const missing = await assess();
  assert.deepEqual(missing.opportunities,[]);
  assert.equal(missing.assessments[0].opening.reproduction.status,'unavailable');
  assert.equal(missing.assessments[0].id,first.id);
  const reopened = new Store(workspace);
  try {
    const {profile,factoryId} = reopened.events({type:'workspace_config'}).at(-1).payload;
    const current = reviewedCandidates(new Controller({store:reopened,profile,factoryId}));
    assert.equal(current.length,1);
    assert.deepEqual(current[0].source_ref,missing.assessments[0].assessment_ref);
    assert.equal(current[0].checks.reproduction,'unavailable');
  } finally { reopened.close(); }
  target.reproduction = reproduction;
  review.session_cost = {...costs,tokens:1000};
  const insufficient = await assess();
  assert.deepEqual(insufficient.opportunities,[]);
  assert.equal(insufficient.assessments[0].opening.budget.status,'unavailable');
  review.session_cost = costs;
  target.mandatory_checks = [{test_id:'missing',check:'unreported'}];
  assert.equal((await assess()).assessments[0].opening.parent_sound.status,'unavailable');
  target.mandatory_checks = [{test_id:'output-parity',check:'output-match'}];
  target.headroom_minimum = 0.75;
  const belowThreshold = await assess();
  assert.deepEqual(belowThreshold.opportunities,[]);
  assert.equal(belowThreshold.assessments[0].opening.headroom.status,'failed');
  target.kind = 'verifier';
  const verifier = await assess();
  assert.deepEqual(verifier.opportunities,[]);
  assert.ok(verifier.unavailable.some(gap => /Verifier request/.test(gap.reason)));
  assert.equal(verifier.inspections[0].revision,revision);
  assert.equal(verifier.inspections[0].run_decision,'unavailable');
}

test('assess admits one independently reproduced TTFT opportunity and rechecks the five conditions on replay', t => testAssessment(t));
test('assess uses a positive normalized headroom for a reproduced lower-throughput regression', t => testAssessment(t, decodeThroughput));
