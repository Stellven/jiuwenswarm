import { execFile } from 'node:child_process';
import { createHash } from 'node:crypto';
import { lstat, realpath } from 'node:fs/promises';
import path from 'node:path';
import { promisify } from 'node:util';
import { inspectSources } from '../../rsi/inspect/index.js';
import { iterationPath } from './iteration-authority.js';

const exec = promisify(execFile);
const targetTerms = {
  cc: /\b(?:contract|declaration|provider|runtime|entrypoint|release|skill|ports?|bindings|capabilities|takes|gives|changes|guarantees)\b|^\s*(?:id|version):/i,
  planner: /\b(?:planner|plan_source|workflow_library|plan_policy|selection|binding|nodes?)\b/i,
  verifier: /\b(?:verifier|verify|verification|criteria|criterion|checks?|verdict|diagnostic_request|conformance|acceptance)\b/i,
};
const oidPattern = /^(?:[a-f0-9]{40}|[a-f0-9]{64})$/;
const treeEntry = /^(100644|100755) blob ([a-f0-9]+) +(\d+)\t([^\0]+)\0$/;

async function gitReader(factoryPath, signal, remaining) {
  const env = Object.fromEntries(Object.entries(process.env).filter(([name]) => !/^GIT_/i.test(name)));
  Object.assign(env, {
    GIT_CONFIG_NOSYSTEM: '1',
    GIT_CONFIG_GLOBAL: '/dev/null',
    GIT_TERMINAL_PROMPT: '0',
    GIT_NO_LAZY_FETCH: '1',
    GIT_ALLOW_PROTOCOL: '',
    LC_ALL: 'C',
  });
  const flags = ['--no-replace-objects','--no-optional-locks','--literal-pathspecs'];
  const run = async (args, { remainingMs = remaining(), maxBuffer = 64 * 1024 } = {}) => {
    if (remainingMs <= 0 || signal?.aborted) throw new Error('Inspection stopped');
    const {stdout} = await exec('git', [
      ...flags,...args,
    ], {
      cwd: factoryPath, env, signal, encoding: 'buffer', windowsHide: true, maxBuffer,
      timeout: Math.max(1, Math.min(2147483647, Math.floor(remainingMs))),
    });
    return stdout;
  };
  try {
    await run(['--no-lazy-fetch','--version']);
    flags.push('--no-lazy-fetch');
  } catch (error) {
    if (error.code !== 129 || !String(error.stderr).includes('unknown option: --no-lazy-fetch')) throw error;
    // Older Git may ignore GIT_NO_LAZY_FETCH. Its effective config must
    // contain no promisor remote. All remote protocols stay disabled.
    try {
      await run(['config','--includes','--get-regexp','^(extensions\\.partialclone|remote\\..*\\.promisor)$']);
      throw new Error('This Git requires a full Factory clone with no promisor configuration');
    } catch (configError) {
      if (configError.code !== 1) throw configError;
    }
  }
  return run;
}

export async function revisionReader({factoryPath,revision,profile,now,signal}) {
  if (typeof revision !== 'string' || !oidPattern.test(revision)) {
    throw new Error('Inspection requires the approved full Factory commit ID');
  }
  const minutes = profile?.onboarding?.inspection_wall_minutes;
  if (!Number.isFinite(minutes) || minutes <= 0) throw new Error('Inspection requires a positive wall-time limit');
  const deadline = now() + minutes * 60 * 1000;
  const timeout = () => deadline - now();
  const info = await lstat(factoryPath);
  if (!info.isDirectory() || info.isSymbolicLink()) throw new Error('Factory source scope must be a real local Git worktree root');
  const root = await realpath(factoryPath);
  const git = await gitReader(root,signal,timeout);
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
  return {root, timeout, async read(relative,{maxBytes,remainingMs}) {
    const limit = () => ({remainingMs:Math.min(remainingMs,timeout())});
    try {
      const entry = (await git(['ls-tree','-z','-l','--full-tree',revision,'--',relative],limit())).toString('utf8');
      if (!entry) return {reason:'Selected path is missing from the approved revision'};
      const match = treeEntry.exec(entry);
      if (!match || match[4] !== relative || match[2].length !== expectedLength) {
        return {reason:'Selected path is outside the regular source file scope'};
      }
      const [,,oid,size] = match;
      if (Number(size) > maxBytes) return {reason:'Byte limit; not read'};
      const data = await git(['cat-file','blob',oid],{...limit(),maxBuffer:Math.max(1,Number(size))});
      const actual = createHash(objectFormat).update(`blob ${data.length}\0`).update(data).digest('hex');
      if (Number(size) !== data.length || oid !== actual) return {reason:'Source blob failed integrity verification'};
      return {data};
    } catch {
      return {reason:signal?.aborted || timeout() <= 0 ? 'Source inspection stopped at its limit' : 'Source object could not be read at the approved revision'};
    }
  }};
}

/** Read author permissions and all selected source bytes from the same pinned commit. */
export async function inspectAuthorChangeScope({factoryPath,target,profile,now = () => Date.now(),signal}) {
  const declaration = target.author_declaration;
  iterationPath(declaration);
  if (path.posix.basename(declaration) !== 'rsi-change-scope.json' ||
      !Array.isArray(target.mutable_paths) || !target.mutable_paths.length || target.mutable_paths.length > 16 ||
      !['cc','planner'].includes(target.kind)) throw new Error('Invalid reviewed author change scope');
  const keys = target.mutable_paths.map(iterationPath);
  if (keys.length !== new Set(keys).size || !target.mutable_paths.every(file => target.paths.includes(file))) {
    throw new Error('Mutable paths must be unique files inside the reviewed source scope');
  }
  const revision = target.factory_revision;
  const {read,timeout} = await revisionReader({factoryPath,revision,profile,now,signal});
  async function source(file,maxBytes) {
    const {data,reason} = await read(file,{maxBytes,remainingMs:timeout()});
    if (!data) throw new Error(`Could not verify ${file} at the reviewed Factory revision. ${reason}`);
    return {data,sha256:createHash('sha256').update(data).digest('hex')};
  }
  const {data,sha256} = await source(declaration,16 * 1024);
  const document = JSON.parse(data.toString('utf8'));
  const allowed = document?.evolution?.may_change;
  const protectedPaths = document?.protected_paths ?? [];
  if (document?.schema !== 'software-factory-rsi/m2-author-change-scope/1' ||
      document.object_id !== target.id || document.target_kind !== target.kind ||
      !['propose','submit'].includes(document.evolution?.rsi) ||
      !Array.isArray(allowed) || !allowed.length || allowed.length > 16 || !Array.isArray(protectedPaths)) {
    throw new Error('The checked-in declaration must authorize changes to this exact object');
  }
  const directory = path.posix.dirname(declaration);
  const scoped = file => {
    iterationPath(file);
    return path.posix.join(directory,file);
  };
  const permits = new Set(allowed.map(entry => {
    if (typeof entry !== 'string' || !entry.startsWith('files:')) throw new Error('Author scope must declare literal file permissions');
    return scoped(entry.slice('files:'.length));
  }));
  const protectedFiles = [...new Set([declaration,...protectedPaths.map(scoped)])];
  const files = [];
  for (const file of target.mutable_paths) {
    const key = iterationPath(file);
    if (!permits.has(file) || protectedFiles.some(protectedFile => {
      const root = iterationPath(protectedFile);
      return key === root || key.startsWith(root + '/') || root.startsWith(key + '/');
    })) throw new Error(`Author declaration does not allow changes to ${file}`);
    const pinned = await source(file,2 * 1024 * 1024);
    files.push({path:file,sha256:pinned.sha256});
  }
  return {object_id:target.id,target_kind:target.kind,factory_revision:revision,path:declaration,sha256,
    mutable_paths:files.map(file => file.path),protected_paths:protectedFiles,files};
}

/** Read public source from an operator-approved commit. The host owns approval and authority checks. */
export async function inspectFactoryRevision({
  factoryPath, revision, target, profile, now = () => Date.now(), signal,
}) {
  if (!target || !Object.hasOwn(targetTerms,target.kind) || typeof target.id !== 'string' ||
      !/^[\w][\w./:@-]{0,255}$/.test(target.id) || !Array.isArray(target.paths) || !target.paths.length) {
    throw new Error('Inspection requires a selected cc, planner or verifier with an ID and explicit source paths');
  }
  const {root,read} = await revisionReader({factoryPath,revision,profile,now,signal});
  const paths = [...new Set(target.paths)];
  const map = await inspectSources({
    factoryPath: root, profile, now, signal, findingPattern: targetTerms[target.kind],
    fixedSnapshot:{paths,read},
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
