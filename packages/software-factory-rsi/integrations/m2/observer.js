import { execFile } from 'node:child_process';
import { mkdir, opendir, realpath, stat } from 'node:fs/promises';
import path from 'node:path';
import { setTimeout as sleep } from 'node:timers/promises';
import { fileURLToPath } from 'node:url';
import { promisify } from 'node:util';
import { ObserverStore } from './observer-store.js';

const read = promisify(execFile);
const reader = fileURLToPath(new URL('./trace.py', import.meta.url));
export const observerDatabase = 'observer.sqlite';

async function realLocation(location) {
  try {
    return await realpath(location);
  } catch (error) {
    const parent = path.dirname(location);
    if (error.code !== 'ENOENT' || parent === location) throw error;
    return path.join(await realLocation(parent), path.basename(location));
  }
}

async function statOptional(location) {
  try {
    return await stat(location, { bigint: true });
  } catch (error) {
    if (error.code !== 'ENOENT') throw error;
    return null;
  }
}

async function fingerprint(home) {
  const db = await statOptional(path.join(home, 'factory.sqlite'));
  if (!db?.isFile()) return null;
  const wal = await statOptional(path.join(home, 'factory.sqlite-wal'));
  const stamp = file => file && [file.dev, file.ino, file.size, file.mtimeNs, file.ctimeNs].join('/');
  return { fileKey: `${db.dev}/${db.ino}`, stamp: `${stamp(db)}:${stamp(wal)}` };
}

export async function* factoryHomes(root, origin) {
  yield { home: root, original: origin };
  let entries;
  try {
    entries = await opendir(root);
  } catch (error) {
    if (error.code === 'ENOENT') return;
    throw error;
  }
  const originPath = origin?.startsWith('/') ? path.posix : path.win32;
  for await (const entry of entries) {
    if (entry.isDirectory() && /^sched-[A-Za-z0-9_.-]+$/.test(entry.name)) {
      yield { home: path.join(root, entry.name), original: origin && originPath.join(origin, entry.name) };
    }
  }
}

async function poll(store, source, { python, once, now, signal }) {
  const { factory_home: root, origin_home: origin } = source;
  try {
    for await (const { home, original } of factoryHomes(root, origin)) {
      if (signal?.aborted) return;
      try {
        const current = await fingerprint(home);
        if (!current) continue;
        const previous = store.feed(home);
        const retries = store.retries(home, now(), once);
        if (current.stamp === previous?.stamp && !previous.more && !retries.length) continue;
        const resume = current.fileKey === previous?.file_key ? previous : undefined;
        const args = ['-I', '-B', '-X', 'utf8', reader, '--home', home,
          '--observer-cursor', String(resume?.report_cursor ?? 0), '--observer-task-cursor', String(resume?.task_cursor ?? 0),
          '--observer-retries', JSON.stringify(retries)];
        if (original) args.push('--origin-home', original);
        const { stdout } = await read(python, args, { maxBuffer: 12 * 1024 * 1024, timeout: 45_000, windowsHide: true, signal });
        const page = JSON.parse(stdout);
        if (!signal?.aborted) store.commitPage(home, current, previous, page, now());
      } catch (error) {
        if (!signal?.aborted) store.noteError({ home, message: errorMessage(error) }, now());
      }
    }
  } catch (error) {
    store.noteError({ home: root, message: errorMessage(error) }, now());
  }
  if (!signal?.aborted) store.finishPoll(now());
}

function errorMessage(error) {
  return (error.stderr?.trim() || error.message.split('\n', 1)[0]).slice(0, 1000);
}

export async function observeFactory({
  workspace, factoryHome, originHome = null, pollMs = 15_000, once = false, now = Date.now, signal,
  python = process.platform === 'win32' ? 'python' : 'python3',
}) {
  const output = await realLocation(path.resolve(workspace));
  const root = await realLocation(path.resolve(factoryHome));
  const relative = path.relative(root, output);
  if (!relative || (relative !== '..' && !relative.startsWith(`..${path.sep}`) && !path.isAbsolute(relative))) {
    throw new Error('Observer workspace must be outside the read-only Factory source');
  }
  if (originHome !== null && !path.posix.isAbsolute(originHome) && !path.win32.isAbsolute(originHome)) {
    throw new Error('--origin-home requires the exact original absolute Factory path');
  }
  if (!Number.isSafeInteger(pollMs) || pollMs < 10 || pollMs > 2_147_483_647) {
    throw new Error('--poll-ms must be an integer from 10 to 2147483647');
  }
  await mkdir(output, { recursive: true });
  const source = { factory_home: root, origin_home: originHome };
  const store = new ObserverStore(path.join(output, observerDatabase), source);
  try {
    do {
      await poll(store, source, { python, now, once, signal });
      if (once || signal?.aborted) break;
      await sleep(pollMs, undefined, { signal }).catch(error => {
        if (!signal?.aborted) throw error;
      });
    } while (!signal?.aborted);
    return store.status();
  } finally {
    store.close();
  }
}
