import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { createHash } from 'node:crypto';
import { mkdir, mkdtemp, readFile, rm, writeFile } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import test from 'node:test';
import { inspectFactoryRevision } from '../../integrations/m2/inspection.js';
import { loadProfile } from '../profiles/index.js';

async function factoryFixture(t, files) {
  const factoryPath = await mkdtemp(path.join(tmpdir(), 'rsi-m2-inspection-'));
  t.after(() => rm(factoryPath, {recursive:true,force:true}));
  const git = (...args) => execFileSync('git', args, {cwd:factoryPath,encoding:'utf8',windowsHide:true}).trim();
  git('init', '-q');
  git('config', 'core.autocrlf', 'false');
  for (const [relative, content] of Object.entries(files)) {
    const file = path.join(factoryPath, ...relative.split('/'));
    await mkdir(path.dirname(file), {recursive:true});
    await writeFile(file, content);
  }
  git('add', '.');
  const revision = git('-c', 'user.name=RSI test', '-c', 'user.email=rsi-test@example.test',
    'commit-tree', git('write-tree'), '-m', 'Fixture source');
  const inspect = (target, profile = loadProfile(), pin = revision) =>
    inspectFactoryRevision({factoryPath,revision:pin,target,profile});
  return {factoryPath,revision,inspect,git};
}

test('selected CC, Planner and Verifier citations read the pin instead of the dirty checkout or index', async t => {
  const files = {
    'factory/ccs/engine.json': '{\n  "interface": "sealed release"\n}\n',
    'factory/planner.py': 'def planner():\n    plan_source = "library"\n',
    'factory/verifier.py': 'def check():\n    verdict = "pass"\n',
  };
  const {factoryPath,revision,inspect,git} = await factoryFixture(t, files);
  const planner = path.join(factoryPath, 'factory', 'planner.py');
  await writeFile(planner, 'plan_source = "dirty-staged"\n');
  git('add', 'factory/planner.py');
  await writeFile(planner, 'plan_source = "dirty-worktree"\n');
  const selected = [
    ['cc', 'engine', 'factory/ccs/engine.json', '  "interface": "sealed release"'],
    ['planner', 'm2-planner', 'factory/planner.py', '    plan_source = "library"'],
    ['verifier', 'main', 'factory/verifier.py', '    verdict = "pass"'],
  ];
  for (const [kind,id,file,quote] of selected) {
    const result = await inspect({kind,id,paths:[file]});
    assert.equal(result.revision, revision);
    assert.deepEqual(result.target, {kind,id,paths:[file]});
    assert.equal(result.source_evidence.status, 'available');
    assert.equal(result.source_evidence.provenance, 'operator_approved_factory_commit');
    assert.deepEqual(result.source_evidence.citations.find(citation => citation.line === 2), {
      path:file, line:2, quote, sha256:createHash('sha256').update(files[file]).digest('hex'),
      knowledge_status:'assumed', basis:'code',
    });
    assert.equal(result.run_decision.status, 'unavailable');
  }
  assert.equal(await readFile(planner, 'utf8'), 'plan_source = "dirty-worktree"\n');
  assert.equal(git('show', ':factory/planner.py'), 'plan_source = "dirty-staged"');
});

test('pinned inspection reports scope, missing evidence and protected paths without quoting their contents', async t => {
  const {inspect} = await factoryFixture(t, {
    'factory/public.md': 'workflow: approved\n"api_key": "workflow-sensitive-value"\n',
    'factory/hidden/cases.md': 'workflow: withheld-value\n',
    'factory/external/public.md': 'workflow: excluded-value\n',
    'factory/probe.md': '"visibility": "held_out"\nworkflow: protected-value\n',
    'factory/blob.md': Buffer.from([0, 120, 121, 122]),
    'factory/long.md': 'workflow: over-budget-value'.repeat(10),
    'elsewhere/public.md': 'workflow: other-value\n',
  });
  const profile = loadProfile();
  profile.onboarding.included_paths = ['factory'];
  profile.onboarding.excluded_directories.push('external');
  profile.onboarding.max_file_bytes = 100;
  const paths = [
    'factory/public.md', 'factory/hidden/cases.md', 'factory/external/public.md', 'factory/probe.md',
    'factory/missing.md', 'factory/blob.md', 'factory/long.md', 'elsewhere/public.md',
  ];
  const result = await inspect({kind:'planner',id:'m2-planner',paths}, profile);
  assert.equal(result.source_evidence.status, 'partial');
  assert.deepEqual(result.source_evidence.citations.map(citation => [citation.path,citation.quote]), [
    ['factory/public.md','workflow: approved'],
  ]);
  assert.deepEqual(result.source_evidence.gaps.map(gap => gap.scope).sort(), paths.slice(1).sort());
  assert.match(result.source_evidence.gaps.find(gap => gap.scope === 'factory/missing.md').reason, /missing/);
  assert(!JSON.stringify(result).includes('-value'));
});

test('selected source without evidence is unavailable and mutable revisions are rejected', async t => {
  const {inspect,revision,git} = await factoryFixture(t, {'factory/public.md':'Nothing to report\n'});
  const target = {kind:'planner',id:'m2-planner',paths:['factory/public.md']};
  assert.equal((await inspect(target)).source_evidence.status, 'unavailable');
  for (const pin of ['HEAD', revision.slice(0,12), `${revision}^{commit}`]) {
    await assert.rejects(inspect(target, loadProfile(), pin), /approved full Factory commit ID/);
  }
  await assert.rejects(inspect(target, loadProfile(), git('write-tree')), /exact commit/);
  await assert.rejects(inspect({...target,paths:['../outside.md']}), /normalized repository-relative source paths/);
});

test('replacement refs and symlink blobs cannot substitute source at the approved pin', async t => {
  const {factoryPath,inspect,revision,git} = await factoryFixture(t, {
    'factory/planner.py':'plan_source = "pinned"\n',
    'factory/link.md':'factory/planner.py',
  });
  const link = git('rev-parse', ':factory/link.md');
  git('update-index', '--cacheinfo', `120000,${link},factory/link.md`);
  const linkedRevision = git('-c', 'user.name=RSI test', '-c', 'user.email=rsi-test@example.test',
    'commit-tree', git('write-tree'), '-m', 'Fixture with link');
  await writeFile(path.join(factoryPath, 'factory', 'planner.py'), 'plan_source = "replacement"\n');
  git('add', 'factory/planner.py');
  const replacement = git('-c', 'user.name=RSI test', '-c', 'user.email=rsi-test@example.test',
    'commit-tree', git('write-tree'), '-m', 'Replacement fixture');
  git('replace', revision, replacement);
  const target = {kind:'planner',id:'m2-planner',paths:['factory/planner.py']};
  const pinned = await inspect(target);
  assert.deepEqual(pinned.source_evidence.citations.map(citation => citation.quote), ['plan_source = "pinned"']);
  const symlink = await inspect({...target,paths:['factory/link.md']}, loadProfile(), linkedRevision);
  assert.equal(symlink.source_evidence.status, 'unavailable');
  assert.match(symlink.source_evidence.gaps[0].reason, /regular source file/);
});
