import {plannerFailure} from './planner-failure.mjs';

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

const taskName = id => id.replace(/[_-]/g,' ');

function verificationTask(changes) {
  for (const [node,fields] of Object.entries(changes ?? {})) {
    const deps = fields?.predecessors;
    if (!identifier(node) || !Array.isArray(deps?.after) || !Array.isArray(fields.inputs?.after)) continue;
    const added = deps.after.filter(dep=>identifier(dep) && !deps.before?.includes(dep));
    if (added.some(dep=>fields.inputs.after.some(input=>input?.name === 'input_admission' && input.from === dep+'.input_admission')))
      return taskName(node);
  }
  return null;
}

function schedulerSummary(correction) {
  const node = identifier(correction?.node);
  if (!node) return 'The admission receipt has no recorded scheduler correction.';
  const expected = correction.expected ?? {};
  const criteria = outputs => Array.isArray(outputs) ? outputs.flatMap(output=>Array.isArray(output?.criteria) ? output.criteria : []) : [];
  const previous = new Set(criteria(correction.previous?.outputs));
  if (criteria(expected.outputs).some(line=>typeof line === 'string' && !previous.has(line) &&
    /before dispatch.*admit.*as task inputs/i.test(line) && /verif/i.test(line)))
    return 'The scheduler required verified inputs before the '+taskName(node)+' task could start.';
  const fields = Object.keys(expected).filter(identifier).map(taskName);
  return 'The scheduler revised '+(fields.length ? 'the '+fields.join(' and ')+' for ' : '')+'the '+taskName(node)+' task.';
}

function attemptSummary(db, factory, attemptId, seq) {
  if (!attemptId) return {};
  const attempts = db.prepare(`
    SELECT r.id, r.payload ->> '$.attempt' AS number,
      f.payload ->> '$.status' AS status, coalesce(f.payload ->> '$.reason', f.payload ->> '$.review.cause') AS reason,
      f.payload ->> '$.child.layer' AS layer, p.payload ->> '$.based_on' AS base, p.payload ->> '$.candidate_sha256' AS candidate,
      p.payload ->> '$.hypothesis' AS hypothesis
    FROM events win JOIN events r ON r.type='planner_trial_reserved'
      AND r.payload ->> '$.factory'=win.payload ->> '$.factory' AND r.payload ->> '$.key'=win.payload ->> '$.key'
      AND r.seq<=win.seq
    LEFT JOIN events f ON f.id=r.id || '/finished' AND f.type='planner_trial_finished' AND f.seq<=?
    LEFT JOIN events p ON p.id=r.id || '/proposal' AND p.type='planner_change_proposed' AND p.seq<=?
    WHERE win.id=? AND win.type='planner_trial_reserved' AND win.payload ->> '$.factory'=? AND win.seq<=?
    ORDER BY r.seq`).all(seq,seq,attemptId,factory,seq);
  if (!attempts.length) return {};
  const winner = attempts.pop();
  if (!attempts.length) return {tried:'RSI submitted the edit that was admitted on the first recorded attempt.'};
  const groups = [];
  for (const attempt of attempts) {
    let message = ['error','rejected'].includes(attempt.status) ? plannerFailure(attempt) : 'The journal has no failure reason for this attempt.';
    if (/unmet input need.*fail compilation/i.test(attempt.hypothesis ?? '') && /resolve input need .* before dispatch/i.test(attempt.reason ?? ''))
      message = 'RSI tried stopping compilation when a required input was missing. Factory rejected the edit because the planner could not produce the graph.';
    if (groups.at(-1)?.message === message) groups.at(-1).last = attempt.number;
    else groups.push({first:attempt.number,last:attempt.number,message});
  }
  const tried = groups.map(({first,last,message})=>(first===last ? 'Attempt '+first : 'Attempts '+first+'–'+last)+'. '+message).join(' ');
  const revised = digest(winner.base) && attempts.some(a=>a.status === 'rejected' && a.candidate === winner.base);
  return {tried,retry:'On attempt '+winner.number+', RSI '+(revised ? 'revised the rejected edit' : 'submitted another edit')+' and Factory admitted it.'};
}

function admissionSummary(db, factory, seq, version, p, cases, tests) {
  const attempts = attemptSummary(db,factory,p.attempt_id,seq);
  const names = {trigger:'motivating workload',transfer:'independent workload',control:'control workload'};
  const results = tests.map(test=>{
    const task = verificationTask(cases[test.role]?.changes);
    if (task) return 'The '+names[test.role]+' gained an input verification step before '+task+'.';
    if (test.graph === 'Unchanged graph') return 'The '+names[test.role]+' kept the same graph.';
    if (test.graph === 'Changed graph') return 'The '+names[test.role]+' produced a different graph.';
    return 'The receipt has no graph comparison for the '+names[test.role]+'.';
  });
  if (tests.length) {
    const passed = tests.filter(t=>t.parentPassed===true && t.candidatePassed===true).length;
    results.push('Both planner versions passed the graph checks on '+passed+' of '+tests.length+' workloads.');
  }
  const task = verificationTask(cases.trigger?.changes);
  const effect = task ? 'The initial graph now makes '+task+' wait for verified inputs.' : tests.find(t=>t.role==='trigger')?.deltas[0];
  return {scheduler:schedulerSummary(p.identity?.correction),
    tried:attempts.tried ?? 'The receipt has no linked trial history.',retry:attempts.retry,
    tests:results.join(' ') || 'The receipt has no admission test results.',
    change:'RSI admitted planner '+version.slice(0,12)+'.'+(effect ? ' '+effect : '')};
}

const snapshots = new WeakMap();
export function plannerAdmissions(db, factory) {
  const args = [factory];
  const where = "type='planner_factory_activation' AND payload ->> '$.action'='admit' AND payload ->> '$.factory'=?";
  const {seq} = db.prepare('SELECT max(seq) AS seq FROM events WHERE '+where).get(...args);
  const previous = snapshots.get(db);
  if (previous?.factory === factory && previous.seq === seq) return previous.items;
  const items = [];
  for (const row of db.prepare('SELECT seq,payload FROM events WHERE '+where+' ORDER BY seq DESC').iterate(...args)) {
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
    const summary = admissionSummary(db,factory,row.seq,version,p,cases,tests);
    items.push({version,receipt,generation,workload:identifier(cases.trigger?.task_input?.contract?.id),tests,patch,summary});
  }
  snapshots.set(db,{factory,seq,items});
  return items;
}
