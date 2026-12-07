import {createHash} from 'node:crypto';
import {constants} from 'node:fs';
import {lstat, open, opendir, realpath} from 'node:fs/promises';
import path from 'node:path';
import {safeMessage} from './status.mjs';

const tailLimit = 512 * 1024;
const identity = (home,task) => createHash('sha256').update(home+'\0'+task).digest('hex').slice(0,24);
const safeTask = /^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$/;

async function sessionFile(file, tail) {
  let handle;
  try {
    const before = await lstat(file);
    if (!before.isFile() || await realpath(file) !== file) return '';
    handle = await open(file,constants.O_RDONLY | constants.O_NOFOLLOW | constants.O_NONBLOCK);
    const after = await handle.stat();
    if (!after.isFile() || before.dev !== after.dev || before.ino !== after.ino ||
        (process.platform === 'linux' && await realpath('/proc/self/fd/'+handle.fd) !== file)) return '';
    if (!tail && after.size > tailLimit) return '';
    const size = Math.min(after.size,tailLimit);
    const buf = Buffer.alloc(size);
    const {bytesRead} = await handle.read(buf,0,size,after.size-size);
    const data = buf.toString('utf8',0,bytesRead);
    if (after.size <= size) return data;
    const boundary = data.indexOf('\n');
    return boundary < 0 ? '' : data.slice(boundary+1);
  } catch (error) {
    if (['ENOENT','ENOTDIR','EACCES','EPERM','ELOOP'].includes(error.code)) return '';
    throw error;
  } finally { await handle?.close(); }
}

async function runHome(source,task,id) {
  const root = source.root, origin = source.origin_root ?? root;
  if (!path.isAbsolute(root) || await realpath(root) !== root) return null;
  if (identity(origin,task) === id) return root;
  const originPath = origin.startsWith('/') ? path.posix : path.win32;
  const entries = await opendir(root);
  for await (const entry of entries) {
    if (entry.isDirectory() && identity(originPath.join(origin,entry.name),task) === id) return path.join(root,entry.name);
  }
  return null;
}

// Only the authenticated cockpit calls this reader. The URL supplies an opaque
// run identity. The collector's current verified binding supplies every path.
export async function readRunEvidence(id,view,manifest,now=Date.now()) {
  const age = now-Date.parse(manifest?.discovered);
  if (!manifest?.epoch || view?.topology_epoch !== manifest.epoch || view.at !== manifest.discovered ||
      !(age >= -5000 && age <= 75_000)) return null;
  for (const source of manifest.sources ?? []) {
    const observer = view.observers?.find(row => row.running && row.read_only && !row.error &&
      row.root === source.root && row.origin_root === source.origin_root &&
      (!source.standalone_observer || (row.service === source.standalone_observer && row.standalone_run === id)) &&
      row.runs?.some(run => run.id === id));
    if (!observer || (!source.standalone_observer && !view.studios?.some(s => s.active && s.root === source.root &&
        s.origin_root === source.origin_root && s.runs?.includes(id)))) continue;
    const {task} = observer.runs.find(run => run.id === id);
    if (typeof task !== 'string' || !safeTask.test(task)) continue;
    const home = await runHome(source,task,id);
    if (!home) continue;
    const prefix = path.join(home,'sessions',task);
    const [rawState,...logs] = await Promise.all([sessionFile(prefix+'.state.json',false),
      sessionFile(prefix+'.jsonl',true),sessionFile(prefix+'.scheduler.jsonl',true)]);
    const details = [], comments = [];
    try {
      const state = JSON.parse(rawState);
      if (typeof state.outcome === 'string' && /^[a-z_]{1,48}$/.test(state.outcome)) details.push({label:'Recorded Factory outcome',value:state.outcome});
      if (Number.isSafeInteger(state.turns) && state.turns >= 0) details.push({label:'Recorded Factory turns',value:String(state.turns)});
    } catch { /* Older runs may have a transcript without a published state. */ }
    for (const [index,data] of logs.entries()) {
      const recent = [];
      for (const line of data.split('\n')) {
        if (!line.includes('"chat.final"')) continue;
        let record;
        try { record = JSON.parse(line); } catch { continue; }
        if (record?.event_type !== 'chat.final' || typeof record.content !== 'string' || !record.content.trim()) continue;
        const time = new Date(typeof record.t === 'number' ? record.t*1000 : NaN);
        recent.push({agent:index ? 'Factory scheduler' : 'Factory agent',
          text:safeMessage(record.content,[view.host,source.root,source.origin_root]),
          at:Number.isFinite(time.getTime()) ? time.toISOString() : null});
      }
      comments.push(...recent.slice(-3));
    }
    comments.sort((a,b) => (b.at ?? '').localeCompare(a.at ?? ''));
    return {comments,details,refs:[]};
  }
  return null;
}
