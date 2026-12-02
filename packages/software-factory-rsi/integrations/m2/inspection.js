import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { lstat, realpath } from 'node:fs/promises';
import path from 'node:path';
import { promisify } from 'node:util';
import { inspectSources } from '../../rsi/inspect/index.js';

const exec = promisify(execFile);
const targetTerms = {
  cc: /\b(?:contract|declaration|provider|runtime|entrypoint|release|skill|ports?|bindings|capabilities|takes|gives|changes|guarantees)\b|^\s*(?:id|version):/i,
  planner: /\b(?:planner|plan_source|workflow_library|plan_policy|selection|binding|nodes?)\b/i,
  verifier: /\b(?:verifier|verify|verification|criteria|criterion|checks?|verdict|diagnostic_request|conformance|acceptance)\b/i,
};
const oidPattern = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/;
const treeEntry = /^(100644|100755) blob ([a-f0-9]+) +(\d+)\t([^\0]+)\0$/;

function gitReader(factoryPath, signal) {
  const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => !/^GIT_/i.test(name)));
  Object.assign(env, {
    GIT_CONFIG_NOSYSTEM: '1',
    GIT_CONFIG_GLOBAL: '/dev/null',
    GIT_TERMINAL_PROMPT: '0',
    GIT_NO_LAZY_FETCH: '1',
    GIT_ALLOW_PROTOCOL: '',
  });
  return async (args, { remainingMs, maxBuffer = 64 * 1024 }) => {
    if (remainingMs <= 0 || signal?.aborted) throw new Error('Inspection stopped');
    const {stdout} = await exec('git', [
      '--no-replace-objects', '--no-lazy-fetch', '--no-optional-locks', '--literal-pathspecs',
      ...args,
    ], {
      cwd: factoryPath, env, signal, encoding: 'buffer', windowsHide: true, maxBuffer,
      timeout: Math.max(1, Math.min(2147483647, Math.floor(remainingMs))),
    });
    return stdout;
  };
}

/** Read public source from an operator-approved commit. The host owns approval and authority checks. */
export async function inspectFactoryRevision({
  factoryPath, revision, target, profile, now = () => Date.now(), signal,
}) {
  if (typeof revision !== 'string' || !oidPattern.test(revision)) {
    throw new Error('Inspection requires the approved full Factory commit ID');
  }
  if (!target || !Object.hasOwn(targetTerms, target.kind) || typeof target.id !== 'string' ||
      !/^[\w][\w./:@-]{0,255}$/.test(target.id) || !Array.isArray(target.paths) || !target.paths.length) {
    throw new Error('Inspection requires a selected cc, planner or verifier with an ID and explicit source paths');
  }
  const minutes = profile?.onboarding?.inspection_wall_minutes;
  if (!Number.isFinite(minutes) || minutes <= 0) throw new Error('Inspection requires a positive wall-time limit');
  const deadline = now() + minutes * 60 * 1000;
  const timeout = () => deadline - now();
  const info = await lstat(factoryPath);
  if (!info.isDirectory() || info.isSymbolicLink()) throw new Error('Factory source scope must be a real local Git worktree root');
  const root = await realpath(factoryPath);
  const git = gitReader(root, signal);
  let gitRoot, type, objectFormat;
  try {
    gitRoot = (await git(['rev-parse', '--show-toplevel'], {remainingMs:timeout()})).toString('utf8').trimEnd();
    objectFormat = (await git(['rev-parse', '--show-object-format'], {remainingMs:timeout()})).toString('utf8').trim();
    type = (await git(['cat-file', '-t', revision], {remainingMs:timeout()})).toString('utf8').trim();
  } catch {
    throw new Error('Could not verify the approved Factory commit in the local Git worktree');
  }
  if (await realpath(gitRoot) !== root) throw new Error('Factory source scope must be the Git worktree root');
  const expectedLength = {sha1:40,sha256:64}[objectFormat];
  if (type !== 'commit' || revision.length !== expectedLength) throw new Error('Approved Factory revision must identify an exact commit');

  const paths = [...new Set(target.paths)];
  const map = await inspectSources({
    factoryPath: root, profile, now, signal, findingPattern: targetTerms[target.kind],
    fixedSnapshot: {
      paths,
      async read(relative, {maxBytes, remainingMs}) {
        const limit = () => ({remainingMs:Math.min(remainingMs, timeout())});
        try {
          const entry = (await git(['ls-tree', '-z', '-l', '--full-tree', revision, '--', relative], limit())).toString('utf8');
          if (!entry) return {reason:'Selected path is missing from the approved revision'};
          const match = treeEntry.exec(entry);
          if (!match || match[4] !== relative || match[2].length !== expectedLength) {
            return {reason:'Selected path is outside the regular source file scope'};
          }
          const [, , oid, size] = match;
          if (Number(size) > maxBytes) return {reason:'Byte limit; not read'};
          const data = await git(['cat-file', 'blob', oid], {...limit(), maxBuffer:Math.max(1, Number(size))});
          const actual = createHash(objectFormat).update(`blob ${data.length}\0`).update(data).digest('hex');
          if (Number(size) !== data.length || oid !== actual) return {reason:'Source blob failed integrity verification'};
          return {data};
        } catch {
          return {reason:signal?.aborted || timeout() <= 0 ? 'Source inspection stopped at its limit' : 'Source object could not be read at the approved revision'};
        }
      },
    },
  });

  const citations = map.findings.filter(finding => finding.status === 'current').map(finding => ({
    ...finding.source, knowledge_status:finding.knowledge_status, basis:finding.basis,
  }));
  const gaps = map.gaps.filter(gap => !gap.operation);
  for (const source of map.sources) {
    if (!citations.some(citation => citation.path === source.path) && !gaps.some(gap => gap.scope === source.path)) {
      gaps.push({scope:source.path,reason:'No safe matching citation found within the inspection limits'});
    }
  }
  return {
    schema_version:'1',
    target:{kind:target.kind,id:target.id,paths},
    revision,
    source_evidence:{
      status:citations.length === 0 ? 'unavailable' : gaps.length || map.partial ? 'partial' : 'available',
      provenance:'operator_approved_factory_commit',
      citations,
      gaps,
    },
    run_decision:{
      status:'unavailable',
      reason:'A source citation describes the approved commit. A decision for a specific run requires a verified run record and verified lineage to that commit.',
    },
  };
}
