"""Parallel task-graph execution: the pieces the controller and the API share.

A task opts in with ``constraints.parallel = {"max_nodes": n}`` (n > 1); without it, or with n = 1, the controller
works the graph with one worker session exactly as before. With n > 1 the controller runs up to n ready nodes at
once, each in its own worker session (``{task}-{node}-g{gen}``) bound to that node:

* ``FACTORY_NODE_ID`` in the worker's MCP environment binds every capability call to the node (``refuse_cross_node``):
  a submission, node check or graph patch for another node is refused;
* a decision or graph patch that loses a revision race to a sibling is rebased onto the current revision and
  retried (``rebase``) unless the intervening revisions touched this node or published a terminal decision;
* with ``constraints.parallel.worktrees`` each node works in its own git worktree of the owned checkout
  (``node_worktree``): the source base plus the accepted diffs of every done ancestor, applied by digest in
  topological order and committed. A predecessor diff that does not apply is a structured merge failure
  (``merge_failure`` record) and the node does not dispatch.

GPU and model-load work still goes through the jobq queue, which runs jobs one at a time; parallel nodes only
overlap their coding turns and CPU checks.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import subprocess

MERGE_KIND = 'node_merge'
TERMINAL_ACTIONS = {'reject', 'accept', 'report_inconclusive', 'stop_missing_prerequisite'}
NODE_SCOPED = ('node_check.', 'builder.submit', 'lab.submit', 'lab.ab_submit', 'lab_manager.compose',
               'capped_runner.start')


def settings(task):
    """(max_nodes, node_max_turns or None, worktrees) from constraints.parallel; max_nodes 1 is the serial loop."""
    raw = ((task.get('constraints') or {}) if isinstance(task.get('constraints'), dict) else {}).get('parallel') or {}
    if not isinstance(raw, dict):
        raise ValueError('constraints.parallel must be an object')
    cap = raw.get('max_nodes', 1)
    per_node = raw.get('node_max_turns')
    if type(cap) is not int or cap < 1:
        raise ValueError('constraints.parallel.max_nodes must be a positive integer')
    if per_node is not None and (type(per_node) is not int or per_node < 1):
        raise ValueError('constraints.parallel.node_max_turns must be a positive integer')
    return cap, per_node, bool(raw.get('worktrees'))


def bound_node():
    """The graph node this worker process is bound to (FACTORY_NODE_ID), or None for a task-level session."""
    return os.environ.get('FACTORY_NODE_ID', '').strip() or None


def patch_nodes(patch):
    """Every node id a graph patch names (any depth)."""
    found = set()

    def walk(value):
        if isinstance(value, dict):
            if isinstance(value.get('node_id'), str):
                found.add(value['node_id'])
            for child in value.values():
                walk(child)
        elif isinstance(value, list):
            for child in value:
                walk(child)
    walk(patch)
    return found


def check_patch_scope(patch, node_id):
    """A node worker may add nodes and change only its own node."""
    from .store import ScopeDenied
    if not isinstance(patch, dict):
        return
    others = set()
    for operation, changes in patch.items():
        if operation == 'add':
            continue
        others |= patch_nodes(changes) - {node_id}
    if others:
        raise ScopeDenied(f'This worker is bound to node {node_id}; it cannot change {", ".join(sorted(others))}')


def refuse_cross_node(capability, inputs, record=None):
    """Refuse a capability call of a node-bound worker that names, or would act for, another node."""
    from .store import ScopeDenied
    node = bound_node()
    if node is None:
        return
    inputs = inputs if isinstance(inputs, dict) else {}
    named = inputs.get('node_id')
    if named is not None and named != node:
        raise ScopeDenied(f'This worker is bound to node {node}; it cannot submit work for node {named}')
    if named is None and capability.startswith(NODE_SCOPED):
        raise ScopeDenied(f'This worker is bound to node {node}: {capability} must name it (node_id)')
    if capability == 'evidence.plan_patch':
        check_patch_scope(inputs.get('patch'), node)
    if capability == 'evidence.publish' and isinstance(record, dict) and record.get('plan_patch') is not None:
        check_patch_scope(record['plan_patch'], node)


def rebase(host, task_id, node_id, seen_decision_rev, seen_graph_rev):
    """(current decision rev, current graph rev) a stale write of ``node_id`` may be retried on.

    Refused (StaleRevision) when a revision after the ones the worker saw changed this node (any graph patch naming
    it: an operator hold or reopen, a scheduler finalize, a sibling's patch) or published a terminal decision."""
    from .store import StaleRevision
    from .taskgraph import plan_get
    graph = plan_get(host, task_id)
    if seen_graph_rev is not None:
        for entry in graph['history']:
            if entry['rev'] > seen_graph_rev and node_id in patch_nodes(entry.get('patch')):
                raise StaleRevision(f'Graph revision {entry["rev"]} ({entry.get("origin")}) changed node {node_id} '
                                    'after the revision this write saw; read the plan again')
    current = host.get_task(task_id)['current_decision_rev']
    if seen_decision_rev is not None:
        for (action,) in host._db.execute('SELECT action FROM decisions WHERE task_id=? AND rev>?',
                                          (task_id, seen_decision_rev)):
            if (json.loads(action or '{}') or {}).get('type') in TERMINAL_ACTIONS:
                raise StaleRevision('A terminal decision was published after the revision this write saw')
    return current, graph['rev']


RETRIES = 5


def publish_decision(store, task_id, expected_rev, record):
    """advance_decision; a node-bound worker's stale write is rebased and retried (see rebase)."""
    from .store import StaleRevision
    node = bound_node()
    host = getattr(store, '_store', store)
    for attempt in range(RETRIES + 1):
        try:
            return store.advance_decision(task_id, expected_rev, record)
        except StaleRevision:
            if node is None or attempt == RETRIES or type(expected_rev) is not int:
                raise
            graph_rev = record.get('expected_graph_rev')
            expected_rev, now_graph = rebase(host, task_id, node, expected_rev, graph_rev)
            if graph_rev is not None:
                record = dict(record, expected_graph_rev=now_graph)


def publish_patch(store, task_id, patch, expected_graph_rev, decision_rev):
    """taskgraph.plan_patch; a node-bound worker's stale patch is rebased and retried (see rebase)."""
    from .store import StaleRevision
    from .taskgraph import plan_patch
    node = bound_node()
    host = getattr(store, '_store', store)
    for attempt in range(RETRIES + 1):
        try:
            return plan_patch(store, task_id, patch, expected_graph_rev, decision_rev)
        except StaleRevision:
            if node is None or attempt == RETRIES or type(expected_graph_rev) is not int:
                raise
            _, expected_graph_rev = rebase(host, task_id, node, None, expected_graph_rev)


def node_signature(host, task_id, node_id):
    """What a turn on a node can change: the graph node, its attempts and the records naming it."""
    from .taskgraph import plan_get
    node = next((n for n in plan_get(host, task_id)['nodes'] if n['node_id'] == node_id), None)
    attempts = [r[0] for r in host._db.execute('SELECT request FROM attempts WHERE task_id=?', (task_id,))
                if (json.loads(r[0] or '{}') or {}).get('node_id') == node_id]
    records = host._db.execute("""SELECT COUNT(*) FROM observations WHERE task_id=? AND json_extract("values", '$.node_id')=?""",
                               (task_id, node_id)).fetchone()[0]
    return json.dumps([node, len(attempts), records], sort_keys=True, default=str)


def node_attempts_active(host, task_id, node_id, active_states):
    return any((json.loads(request or '{}') or {}).get('node_id') == node_id
               for request, state in host._db.execute('SELECT request, state FROM attempts WHERE task_id=?', (task_id,))
               if state in active_states)


# -- per-node worktrees and the merge at a join -------------------------------------------------

def _git(cwd, *args, check=True):
    env = dict(os.environ, GIT_AUTHOR_NAME='factory', GIT_AUTHOR_EMAIL='factory@localhost',
               GIT_COMMITTER_NAME='factory', GIT_COMMITTER_EMAIL='factory@localhost')
    return subprocess.run(['git', '-C', str(cwd), *args], capture_output=True, text=True, check=check, env=env)


def ancestors(nodes, node_id):
    """Done ancestors of a node in topological order (dependencies first, planner order among equals)."""
    by_id = {n['node_id']: n for n in nodes}
    order, seen = [], set()

    def visit(key):
        for dep in by_id[key]['depends_on']:
            if dep not in seen:
                seen.add(dep)
                visit(dep)
                order.append(dep)
    visit(node_id)
    return [key for key in order if by_id[key]['state'] == 'done']


def accepted_diffs(host, task_id, node):
    """(check obs_id, output, digest, bytes) of every accepted diff output the done node cites."""
    from .node_check import checks_for
    cited = set(node.get('evidence_ids') or [])
    out = []
    for check in checks_for(host, task_id, node['node_id']):
        if (check.get('kind') != 'diff' or not check.get('passed') or check.get('state') != 'finished'
                or check['obs_id'] not in cited):
            continue
        digest = check.get('diff_sha256')
        data = None
        for artifact_id in check.get('source_artifacts') or []:
            row = host._db.execute('SELECT sha256, location FROM artifacts WHERE task_id=? AND artifact_id=?',
                                   (task_id, artifact_id)).fetchone()
            if row and row[0] == digest:
                data = (host.home / row[1]).read_bytes()
                break
        if data is None and check.get('checkout'):  # an unarchived working diff: read the checked checkout
            from .node_check import working_diff
            try:
                data = working_diff(check['checkout'])
            except Exception:  # noqa: BLE001 - reported below as a missing diff
                data = None
        out.append((check['obs_id'], check.get('output', 'change'), digest, data))
    return out


def merge_failure(host, task_id, node_id, values):
    from .scheduler import host_record
    return host_record(host, task_id, MERGE_KIND, dict(values, node_id=node_id, outcome='conflict'),
                       by='controller', module='jiuwenswarm.factory.parallel',
                       limitations='Host record: the accepted predecessor diffs did not combine; the node did not dispatch.')


def node_worktree(host, task_id, node_id, checkout, base, root):
    """The node's own git worktree: ``base`` plus every done ancestor's accepted diff, by digest, in topological
    order, committed so the node's own work is its working diff. Returns (path, None) or (None, failure record)."""
    from .taskgraph import plan_get
    nodes = plan_get(host, task_id)['nodes']
    by_id = {n['node_id']: n for n in nodes}
    plan = []
    for key in ancestors(nodes, node_id):
        for obs_id, output, digest, data in accepted_diffs(host, task_id, by_id[key]):
            plan.append(dict(node_id=key, check=obs_id, output=output, diff_sha256=digest, data=data))
    stamp = hashlib.sha256(json.dumps([base] + [[p['node_id'], p['diff_sha256']] for p in plan]).encode()).hexdigest()[:12]
    path = Path(root) / task_id / f'{node_id}-{stamp}'
    if (path / '.git').exists():
        return path, None
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(checkout, 'worktree', 'add', '--detach', str(path), base)
    applied = []
    for item in plan:
        record = {k: item[k] for k in ('node_id', 'check', 'output', 'diff_sha256')}
        problem = None
        if item['data'] is None:
            problem = 'the accepted diff cannot be read'
        elif hashlib.sha256(item['data']).hexdigest() != item['diff_sha256']:
            problem = 'the diff bytes do not match the accepted digest'
        else:
            done = subprocess.run(['git', '-C', str(path), 'apply', '--index', '--binary', '-'], input=item['data'],
                                  capture_output=True)
            if done.returncode:
                problem = 'does not apply: ' + done.stderr.decode(errors='replace').strip()[:600]
        if problem:
            _git(checkout, 'worktree', 'remove', '--force', str(path), check=False)
            return None, merge_failure(host, task_id, node_id, dict(
                base=base, applied=applied, failed=dict(record, problem=problem),
                remaining=[{k: p[k] for k in ('node_id', 'check', 'diff_sha256')} for p in plan[len(applied) + 1:]]))
        _git(path, 'commit', '-q', '--allow-empty', '-m', f'factory merge: {item["node_id"]} {item["output"]} '
             f'{item["diff_sha256"][:12]}')
        applied.append(record)
    return path, None


def merge_failures(host, task_id, node_id=None):
    from .scheduler import _host_records
    return [dict(values, obs_id=obs_id) for obs_id, values, _ in _host_records(host, task_id, MERGE_KIND)
            if node_id is None or values.get('node_id') == node_id]
