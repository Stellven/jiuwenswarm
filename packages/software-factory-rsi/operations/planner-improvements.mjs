const identifier = value => typeof value === 'string' && /^[a-zA-Z0-9][\w.-]{0,159}$/.test(value) ? value : null;
const digest = value => typeof value === 'string' && /^[a-f0-9]{64}$/.test(value) ? value : null;
const roles = ['trigger','transfer','control'];

function describeNode(node, fields) {
  if (!identifier(node) || !fields || typeof fields !== 'object') return null;
  if (fields.node_id?.after === node && fields.node_id.before == null) return 'Added task ' + node + '.';
  if (fields.node_id?.before === node && fields.node_id.after == null) return 'Removed task ' + node + '.';
  const deps = fields.predecessors;
  if (deps && [deps.before,deps.after].every(v => v == null || Array.isArray(v) && v.every(identifier))) {
    const before = deps.before?.join(', ') || 'none';
    const after = deps.after?.join(', ') || 'none';
    return node + ' prerequisites: ' + before + ' → ' + after + '.';
  }
  const limits = fields.node_limits;
  if (limits) {
    const old = limits.before ?? {}, next = limits.after ?? {};
    const changes = [...new Set([...Object.keys(old),...Object.keys(next)])].filter(key=>identifier(key) &&
      old[key] !== next[key] && [old[key],next[key]].every(v=>v == null || Number.isFinite(v)));
    if (changes.length) return node + ' limits: ' + changes.map(key=>key+' '+(old[key] ?? 'unset')+' → '+(next[key] ?? 'unset')).join(', ')+'.';
  }
  const names = Object.keys(fields).filter(identifier);
  return names.length ? node + ' changed ' + names.join(', ') + '.' : null;
}

function summarizeCase(role, c, run) {
  if (!c?.candidate) return null;
  const before = digest(c.parent?.graph_sha256), after = digest(c.candidate.graph_sha256);
  const changed = Object.entries(c.changes ?? {});
  const deltas = changed.map(([node,fields]) => describeNode(node,fields)).filter(Boolean);
  return {role, run:identifier(run),workload:identifier(c.task_input?.contract?.id), parentPassed:c.parent?.passed ?? null, candidatePassed:c.candidate.passed ?? null,
    graph:before && after ? (before === after ? 'Unchanged graph' : 'Changed graph') : 'Comparison unavailable',
    deltas};
}

const snapshots = new WeakMap();
export function plannerAdmissions(db, factory) {
  const args = [factory];
  const where = "type='planner_factory_activation' AND payload ->> '$.action'='admit' AND payload ->> '$.factory'=?";
  const {seq} = db.prepare('SELECT max(seq) AS seq FROM events WHERE '+where).get(...args);
  const previous = snapshots.get(db);
  if (previous?.factory === factory && previous.seq === seq) return previous.items;
  const items = [];
  for (const row of db.prepare('SELECT payload FROM events WHERE '+where+' ORDER BY seq DESC').iterate(...args)) {
    const {version,receipt,seq:generation,evidence} = JSON.parse(row.payload);
    if (!digest(version) || !digest(receipt)) continue;
    const p = evidence ?? {};
    const cases = p.cases ?? {trigger:{parent:p.parent,candidate:p.child},control:{parent:p.control_parent,candidate:p.control_candidate}};
    const inputs = p.identity?.cases ?? {};
    const tests = roles.map(role=>summarizeCase(role,cases[role],inputs[role]?.run ??
      (Array.isArray(inputs) ? inputs[role === 'control' ? 1 : 0]?.run : null))).filter(Boolean);
    const lines = typeof p.diff === 'string' ? p.diff.split('\n') : [];
    const patch = lines.length ? {added:lines.filter(s=>s.startsWith('+') && !s.startsWith('+++')).length,
      removed:lines.filter(s=>s.startsWith('-') && !s.startsWith('---')).length,
      hunks:lines.flatMap(line=>{const match=/^@@ -(\d+)(?:,\d+)? \+(\d+)(?:,\d+)? @@/.exec(line);
        return match ? [Number(match[2])] : [];})} : null;
    items.push({version,receipt,generation,workload:identifier(cases.trigger?.task_input?.contract?.id),tests,patch});
  }
  snapshots.set(db,{factory,seq,items});
  return items;
}
