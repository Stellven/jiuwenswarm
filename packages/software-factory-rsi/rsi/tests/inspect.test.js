import test from 'node:test';
import assert from 'node:assert/strict';
import { mkdtemp, mkdir, writeFile, rm } from 'node:fs/promises';
import { tmpdir } from 'node:os';
import path from 'node:path';
import { loadProfile } from '../profiles/index.js';
import { inspectSources } from '../inspect/index.js';

async function sourceTree(t, files) {
  const root = await mkdtemp(path.join(tmpdir(), 'rsi-inspect-scope-'));
  t.after(() => rm(root, { recursive: true, force: true }));
  for (const [name, content] of Object.entries(files)) {
    const file = path.join(root, ...name.split('/'));
    await mkdir(path.dirname(file), { recursive: true });
    await writeFile(file, content);
  }
  return root;
}

test('included paths select files and nested subtrees without spending limits on siblings', async t => {
  const factoryPath = await sourceTree(t, {
    'archive/a.md': 'owner: archive',
    'archive/b.md': 'owner: archive',
    'src/active/entry.js': 'entry: main',
    'src/active/nested/flow.md': 'workflow: current',
    'src/active-other/ignored.md': 'owner: ignored',
    'src/unselected.md': 'owner: ignored',
    'README.md': 'owner: selected',
    'README.md.extra.md': 'owner: ignored'
  });
  const profile = loadProfile();
  profile.onboarding.included_paths = ['src/active', 'README.md'];
  profile.onboarding.max_files = 3;
  const map = await inspectSources({ factoryPath, profile });
  assert.deepEqual(map.sources.map(s => s.path).sort(), ['README.md', 'src/active/entry.js', 'src/active/nested/flow.md']);
  assert.equal(map.partial, false);
  assert.deepEqual(map.scope.included_paths, profile.onboarding.included_paths);
});

test('explicit inclusion preserves sensitive paths, excluded directories and text-extension filtering', async t => {
  const factoryPath = await sourceTree(t, {
    'src/public.md': 'owner: public',
    'src/hidden/cases.md': 'owner: protected',
    'src/node_modules/code.js': 'entry: dependency',
    'src/credentials.md': 'owner: protected',
    'src/blob.bin': 'owner: binary',
    'src/key.md': '-----BEGIN PRIVATE KEY-----\nprivate material\n-----END PRIVATE KEY-----'
  });
  const profile = loadProfile();
  profile.onboarding.included_paths = ['src', 'src/hidden/cases.md', 'src/node_modules/code.js'];
  const map = await inspectSources({ factoryPath, profile });
  assert.deepEqual(map.sources.map(s => s.path).sort(), ['src/key.md', 'src/public.md']);
  assert(!JSON.stringify(map).includes('private material'));
  assert(map.gaps.some(g => g.scope === 'src/hidden'));
  assert(map.gaps.some(g => g.scope === 'src/key.md' && g.reason === 'Private key material excluded'));
});

test('invalid included paths fail before source traversal', async () => {
  for (const included_paths of [null, 'src', [null], [1], [''], ['/src'], ['C:/src'], ['C:src'], ['\\server\\share'], ['src\\active'], ['../src'], ['src/../active'], ['./src'], ['src//active'], ['src/'], [' src'], ['src '], ['src./active'], ['src\0active'], ['src/*']]) {
    const profile = loadProfile();
    profile.onboarding.included_paths = included_paths;
    await assert.rejects(inspectSources({ factoryPath: path.join(tmpdir(), 'does-not-exist-inspection-scope'), profile }), /onboarding\.included_paths/);
  }
});

test('omitting inclusion preserves full scope; an empty inclusion reads nothing', async t => {
  const factoryPath = await sourceTree(t, { 'one.md': 'owner: one', 'nested/two.js': 'entry: two' });
  const profile = loadProfile();
  const full = await inspectSources({ factoryPath, profile });
  assert.equal(full.sources.length, 2);
  assert.equal(Object.hasOwn(full.scope, 'included_paths'), false);
  profile.onboarding.included_paths = [];
  const empty = await inspectSources({ factoryPath, profile });
  assert.equal(empty.sources.length, 0);
  assert.equal(empty.partial, false);
});
