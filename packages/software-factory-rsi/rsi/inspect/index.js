import { readdir, open, lstat } from 'node:fs/promises';
import path from 'node:path';
import { createHash } from 'node:crypto';

const hash = value => createHash('sha256').update(value).digest('hex');
const sensitive = /(?:^|[\/._-])(?:secrets?|credentials?|hidden|holdout|replay[-_]?set|env|id_rsa|custodian)(?:$|[\/._-])|\.(?:pem|key|p12|pfx)$/i;
const credential = /(?:password|passwd|secret|token|api[_-]?key|private[_-]?key)\s*[:=]|-----BEGIN .*PRIVATE KEY|\b(?:sk-|ghp_|AKIA)[A-Za-z0-9]/i;
export function redact(text) {
  return String(text).replace(/-----BEGIN [^-]*PRIVATE KEY-----[\s\S]*?(?:-----END [^-]*PRIVATE KEY-----|$)/g,'[REDACTED private key]').split('\n').map(line => credential.test(line) ? '[REDACTED sensitive line]' : line).join('\n');
}
async function boundedRead(file,limit) {
  const handle=await open(file,'r');
  try {
    const stat=await handle.stat();
    if(!stat.isFile()||stat.size>limit)throw new Error('Source exceeds byte limit');
    const buffer=Buffer.alloc(stat.size),result=await handle.read(buffer,0,buffer.length,0);
    if(result.bytesRead!==stat.size||(await handle.stat()).size!==stat.size)throw new Error('Source changed during read');
    return buffer;
  } finally {await handle.close();}
}
function requireLimits(profile, refresh) {
  const p = profile.onboarding;
  for (const key of ['max_files', 'max_file_bytes', 'max_total_bytes', 'max_findings', 'max_quote_chars', refresh ? 'refresh_wall_minutes' : 'inspection_wall_minutes']) {
    if (!Number.isFinite(p?.[key]) || p[key] <= 0) throw new Error(`Inspection profile missing positive onboarding.${key}`);
  }
  if (!Array.isArray(p.excluded_directories) || !Array.isArray(p.text_extensions)) throw new Error('Inspection profile requires excluded_directories and text_extensions');
  if (p.included_paths !== undefined) {
    if (!Array.isArray(p.included_paths) || p.included_paths.some(value =>
      typeof value !== 'string' || !value || value !== value.trim() || /[\\:\x00-\x1f<>"|?*]/.test(value) ||
      value.split('/').some(segment => !segment || segment === '.' || segment === '..' || /[.\s]$/.test(segment)))) {
      throw new Error('Inspection onboarding.included_paths must contain normalized relative paths using forward slashes');
    }
  }
  return p;
}
export const OPERATIONS = ['describe_factory','snapshot_sources','list_targets','read_target','read_runs','read_trace','read_budget','check_mapping','create_child','submit_factory_attempt','submit_lab_experiment','read_operation','cancel_operation','collect_artifacts','request_qualification','verify_attestation','admit_child','promote','roll_back','read_events'];
const levelFor = op => ['promote','roll_back','submit_factory_attempt'].includes(op) ? 'A3' : ['create_child','request_qualification','verify_attestation','admit_child'].includes(op) ? 'A2' : ['read_runs','read_trace','submit_lab_experiment'].includes(op) ? 'A1' : 'A0';

/** Source text is untrusted evidence. This function never imports or executes it. */
export async function inspectSources({ factoryPath, profile, previous = null, now = () => Date.now(), signal }) {
  const limits = requireLimits(profile, Boolean(previous));
  const started = now();
  const deadline = started + limits[previous ? 'refresh_wall_minutes' : 'inspection_wall_minutes'] * 60 * 1000;
  const root = await lstat(factoryPath);
  if (!root.isDirectory() || root.isSymbolicLink()) throw new Error('Source scope must be a real local directory');
  const sources = [], findings = [], gaps = [], documents = [];
  let bytes = 0, stopped = false;
  const expired = () => signal?.aborted || now() >= deadline;
  async function walk(dir) {
    if (expired()) { stopped = true; return; }
    const entries = (await readdir(dir, { withFileTypes: true })).sort((a,b) => a.name.localeCompare(b.name));
    for (const entry of entries) {
      if (expired()) { stopped = true; return; }
      const full = path.join(dir, entry.name), relative = path.relative(factoryPath, full).split(path.sep).join('/');
      // Walk ancestors of selected paths, but read only selected files/subtrees.
      // Inclusion never overrides the existing sensitive-path or directory rules.
      if (limits.included_paths !== undefined && !limits.included_paths.some(selected =>
        relative === selected || relative.startsWith(selected + '/') || (entry.isDirectory() && selected.startsWith(relative + '/')))) continue;
      if (sources.length >= limits.max_files) { stopped = true; return; }
      if (entry.isSymbolicLink() || sensitive.test(relative)) { gaps.push({scope:relative,reason:'Excluded sensitive path or symbolic link'}); continue; }
      if (entry.isDirectory()) { if (!limits.excluded_directories.includes(entry.name)) await walk(full); continue; }
      if (!entry.isFile() || !limits.text_extensions.includes(path.extname(entry.name).toLowerCase())) continue;
      const stat = await lstat(full);
      if (stat.size > limits.max_file_bytes || bytes + stat.size > limits.max_total_bytes) { gaps.push({scope:relative,reason:'Byte limit; not read'}); continue; }
      let data;
      try {data = await boundedRead(full,limits.max_file_bytes);}catch {gaps.push({scope:relative,reason:'Source changed or unreadable'});continue;}
      if (data.length > limits.max_file_bytes || bytes + data.length > limits.max_total_bytes) { gaps.push({scope:relative,reason:'Source grew beyond byte limit'}); continue; }
      bytes += data.length;
      sources.push({path:relative,sha256:hash(data),bytes:data.length});
      documents.push({path:relative,data,full});
    }
  }
  await walk(path.resolve(factoryPath));
  // Validate the captured snapshot without executing git hooks or factory commands.
  const unstable = [];
  for (const doc of documents) {
    if (expired()) { stopped = true; unstable.push(doc.path); continue; }
    try { if (hash(await boundedRead(doc.full,limits.max_file_bytes)) !== sources.find(s=>s.path===doc.path).sha256) unstable.push(doc.path); }
    catch { unstable.push(doc.path); }
  }
  const prior = new Map((previous?.findings ?? []).map(f => [f.id, f]));
  const claims = new Map();
  for (const doc of documents) {
    if(expired()){stopped=true;break;}
    if (unstable.includes(doc.path)) continue;
    const source = sources.find(s=>s.path===doc.path);
    const oldSource = previous?.sources?.find(s=>s.path===doc.path);
    if (oldSource?.sha256 === source.sha256) {
      for (const finding of previous.findings.filter(f => f.source.path === doc.path && f.status === 'current')) {
        if (findings.length < limits.max_findings) findings.push(structuredClone(finding));
      }
      continue;
    }
    const documented = /\.(?:md|txt|rst)$/i.test(doc.path);
    const raw=doc.data.toString('utf8');
    if(/-----BEGIN [^-]*PRIVATE KEY-----/.test(raw)){gaps.push({scope:doc.path,reason:'Private key material excluded'});continue;}
    if(/(?:custodian[_ -]only|hidden[_ -](?:inputs?|cases?|fixtures?)\s*[:=]|holdout[_ -](?:inputs?|cases?)\s*[:=]|replay[_ -]set\s*[:=])/i.test(raw)){gaps.push({scope:doc.path,reason:'Potential protected evaluation content excluded'});continue;}
    const lines = raw.split(/\r?\n/);
    for (let index=0; index<lines.length && findings.length<limits.max_findings; index++) {
      if(expired()){stopped=true;break;}
      const line = lines[index];
      if (credential.test(line)) continue;
      if (!/\b(?:entry|workflow|pipeline|build|deliver|capsule|verifier|gate|owner|budget|lab|referee|interface|may_change|exports?|scripts?)\b/i.test(line)) continue;
      const quote = redact(line).slice(0,limits.max_quote_chars);
      const keyValue = line.match(/^\s*["']?([\w.-]+)["']?\s*[:=]\s*["']?([^"'\n,;}]+)/);
      const claim = keyValue ? {key:keyValue[1].toLowerCase(),value:keyValue[2].trim()} : null;
      const f = {id:`finding/${hash(`${doc.path}:${index}:${quote}`)}`,text:documented ? `Document states: ${quote}` : `Source contains: ${quote}`,knowledge_status:documented?'reported':'assumed',basis:documented?'document':'code',status:'current',source:{path:doc.path,line:index+1,quote,sha256:source.sha256},dependencies:[{path:doc.path,sha256:source.sha256}],claim};
      findings.push(f);
    }
  }
  for (const f of findings) if (f.claim) { const list=claims.get(f.claim.key)??[]; list.push(f); claims.set(f.claim.key,list); }
  const conflicts=[];
  for (const [key,list] of claims) if (new Set(list.map(f=>f.claim.value)).size>1) {
    const code=list.filter(f=>f.basis==='code');
    conflicts.push({key,finding_ids:list.map(f=>f.id),reason:'Conflicting literal declarations; semantic equivalence requires adapter review'});
    if (code.length && new Set(code.map(f=>f.claim.value)).size===1) for (const f of list) if (f.basis==='document' && f.claim.value!==code[0].claim.value) f.status='contradicted';
  }
  for (const old of prior.values()) if (!findings.some(f=>f.id===old.id) && findings.length<limits.max_findings) findings.push({...old,status:'stale'});
  if(findings.length>=limits.max_findings)gaps.push({scope:'findings',reason:'Finding limit reached; previous immutable map preserves omitted identities'});
  const readiness=OPERATIONS.map(operation=>({operation,status:'unavailable',level:levelFor(operation),evidence:[],reason:'No factory adapter has verified this operation; source inspection grants no execution authority'}));
  const question_reports=[
    {question:'How does a task become a product?',pattern:/entry|workflow|pipeline|build|deliver/i},
    {question:'What is reusable?',pattern:/capsule|interface|may_change|exports?|workflow/i},
    {question:'How is work judged?',pattern:/verifier|gate|lab|referee|judg/i},
    {question:'Who owns what?',pattern:/owner|budget/i}
  ].map(({question,pattern})=>({question,finding_ids:findings.filter(f=>f.status==='current'&&pattern.test(f.text)).map(f=>f.id),interpretation:'Literal source-backed candidates; a reviewed adapter must establish factory semantics'}));
  const snapshot = {schema_version:'1',factory_path:path.resolve(factoryPath),created_at:new Date(started).toISOString(),sources,findings,conflicts,readiness,mapping:[],question_reports,scope:{files:sources.length,bytes,excluded_directories:limits.excluded_directories,text_extensions:limits.text_extensions,...(limits.included_paths !== undefined ? {included_paths:[...limits.included_paths]} : {})},partial:stopped||unstable.length>0,gaps:[...gaps,...unstable.map(scope=>({scope,reason:'Snapshot changed or could not be revalidated; no findings published'})),...readiness.map(r=>({operation:r.operation,level:r.level,reason:r.reason}))],questions:question_reports.map(q=>q.question),not_found:'No match means not found within the stated source scope, never absent',refresh_of:previous?.snapshot_sha256??null};
  snapshot.snapshot_sha256=hash(JSON.stringify(snapshot));
  return snapshot;
}

export function affectedSessions(previous, next, sessions) {
  const changed=new Set(previous.sources.filter(s=>!next.sources.some(n=>n.path===s.path&&n.sha256===s.sha256)).map(s=>s.path));
  return sessions.filter(s=>(s.map_dependencies??[]).some(d=>changed.has(d.path))).map(s=>({session_id:s.id,action:'pause_and_reconcile',pinned_map:s.mapRef,changed_paths:[...changed]}));
}
