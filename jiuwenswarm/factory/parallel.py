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
  (``merge_failure`` record, ``node_merge`` outcome conflict) and the node does not dispatch; the conflict reaches
  the scheduler as a revise candidate (``scheduler_actions.failures``), which may reopen a predecessor with a brief
  (``reopen_for_merge``), revise the join's final (the join then resolves the conflicting diffs itself), request a
  capsule or a replan;
* worktrees live under ``<home>/node-worktrees/<task>/<node>-<stamp>`` and are registered in
  ``<home>/cleanup/registry.jsonl``; ``remove_node_worktrees`` removes those of finished nodes (never a running
  one's), at task end the controller integrates every done node's accepted diff (``integrate``: one commit, ref
  ``refs/factory/<task>/integrated``, one diff archived by digest) and removes the task's worktrees.

GPU and model-load work still goes through the jobq queue, which runs jobs one at a time; parallel nodes only
overlap their coding turns and CPU checks.
"""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import stat
import subprocess

MERGE_KIND = 'node_merge'
INTEGRATION_KIND, ARCHIVE_KIND = 'node_integration', 'node_diff_archive'
CARRY_KIND = 'node_candidate_carry'
TERMINAL_ACTIONS = {'reject', 'accept', 'report_inconclusive', 'stop_missing_prerequisite'}
NODE_SCOPED = ('capsule_check.', 'node_verifier.', 'node_check.', 'builder.submit', 'lab.submit', 'lab.ab_submit', 'lab_manager.compose',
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
    proven = raw.get('max_parallel')  # the planner's TLC proof covers at most this many nodes at once
    if proven is not None and (type(proven) is not int or cap > proven):
        raise ValueError(f'constraints.parallel.max_nodes {cap} exceeds the proven max_parallel {proven}')
    holds(task, bool(raw.get('worktrees')))  # a malformed exclusive map is refused before the run starts
    return cap, per_node, bool(raw.get('worktrees'))


def holds(task, worktrees):
    """``hold(node) -> resources the node holds from its start until it is done`` (a graph node dict). Two nodes that
    hold the same resource never run at once. The map is the planner's proven execution model (``exclusive``: a
    node that writes the workspace holds ``checkout``, a build holds ``builder``), carried in constraints.parallel.

    ``checkout`` is the one shared source checkout: it exists only for a task with a source and without per-node
    worktrees, and then every node the map does not name (a task not handed off by the planner, or a node added
    during the run) holds it too. Such a node holds ``builder`` when it is a build."""
    raw = (((task.get('constraints') or {}) if isinstance(task.get('constraints'), dict) else {}).get('parallel') or {})
    found = raw.get('exclusive') if isinstance(raw, dict) else None
    if found is not None and (not isinstance(found, dict) or not all(
            isinstance(v, list) and all(isinstance(r, str) for r in v) for v in found.values())):
        raise ValueError('constraints.parallel.exclusive must map node ids to lists of resource names')
    shared = bool(task.get('source')) and not worktrees

    def _normalize(resources):
        if shared:
            return {'checkout' if r.startswith('checkout:') else r for r in resources}
        return set(resources) - {'checkout'}

    named = {key: _normalize(value) for key, value in (found or {}).items()}

    def hold(node):
        base = set(named[node['node_id']]) if node['node_id'] in named else (
            ({'checkout'} if shared else set()) | ({'builder'} if node.get('kind') == 'build' else set())
        )
        if shared and node.get('kind') in {'integrate', 'merge', 'build', 'tune'}:
            base.add('checkout')
        bid = branch_identifier(node)
        if worktrees and bid:
            base.add('branch:' + bid)
        return base
    return hold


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


def _require_final_for_patch(host, task_id, patch):
    """An actor can propose new plan nodes and can advance a node only under its scheduler final."""
    from .scheduler_actions import require_running
    from .taskgraph import plan_get
    if not isinstance(patch, dict):
        return
    require_running(host, task_id)
    if any(node.get('state', 'proposed') not in {'proposed', 'cancelled', 'superseded'}
           for node in patch.get('add', []) if isinstance(node, dict)):
        raise ValueError('New graph nodes start proposed until the scheduler writes their finals')
    nodes = {n['node_id']: n for n in plan_get(host, task_id)['nodes']}
    for update in patch.get('update', []):
        if not isinstance(update, dict) or update.get('state') not in {'ready', 'running', 'done'}:
            continue
        node = nodes.get(update.get('node_id'))
        if node is not None and not node.get('final_contract'):
            raise ValueError(f'Node {node["node_id"]} needs its scheduler final before it can become {update["state"]}')


def publish_decision(store, task_id, expected_rev, record):
    """advance_decision; a node-bound worker's stale write is rebased and retried (see rebase)."""
    from .store import StaleRevision
    node = bound_node()
    host = getattr(store, '_store', store)
    from .scheduler_actions import require_running
    for attempt in range(RETRIES + 1):
        try:
            require_running(host, task_id)
            _require_final_for_patch(host, task_id, record.get('plan_patch'))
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
            _require_final_for_patch(host, task_id, patch)
            return plan_patch(store, task_id, patch, expected_graph_rev, decision_rev)
        except StaleRevision:
            if node is None or attempt == RETRIES or type(expected_graph_rev) is not int:
                raise
            _, expected_graph_rev = rebase(host, task_id, node, None, expected_graph_rev)


def node_signature(host, task_id, node_id):
    """Progress on the node, including a Lab request published for its frozen delivery dispatch."""
    from .taskgraph import plan_get
    node = next((n for n in plan_get(host, task_id)['nodes'] if n['node_id'] == node_id), None)
    attempts = [r[0] for r in host._db.execute('SELECT request FROM attempts WHERE task_id=?', (task_id,))
                if (json.loads(r[0] or '{}') or {}).get('node_id') == node_id]
    records = host._db.execute("""SELECT COUNT(*) FROM observations WHERE task_id=? AND json_extract("values", '$.node_id')=?""",
                               (task_id, node_id)).fetchone()[0]
    report_request = None
    if node and node['kind'] == 'deliver' and node.get('final_contract'):
        from .final_binding import frozen_binding
        from .lab_manager import latest_report_requests

        binding = frozen_binding(host, task_id, node_id)
        if binding:
            report_request = latest_report_requests(host, task_id, {node_id: binding}).get(node_id)
    return json.dumps([node, len(attempts), records, report_request], sort_keys=True, default=str)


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


def _archived(host, task_id, node_id):
    """{(check obs_id, digest): artifact_id} of working diffs archived before a node worktree was removed."""
    from .scheduler import _host_records
    return {(v.get('check'), v.get('diff_sha256')): v.get('artifact_id')
            for _, v, _ in _host_records(host, task_id, ARCHIVE_KIND) if v.get('node_id') == node_id}


def accepted_diffs(host, task_id, node, read=True):
    """(check obs_id, output, digest, bytes) of every accepted diff output the done node cites (bytes None when
    ``read`` is false or the diff cannot be read)."""
    from .node_check import accepted_entries, outputs_of

    archived = _archived(host, task_id, node['node_id']) if read else {}
    out = []
    for output in outputs_of(node['check']) if node.get('check') else []:
        if output['kind'] != 'diff':
            continue
        checks = accepted_entries(host, task_id, node, output['name'])
        if not checks:
            continue
        check = checks[0]
        digest = check.get('diff_sha256')
        data = None
        artifacts = list(check.get('source_artifacts') or [])
        if (check['obs_id'], digest) in archived:
            artifacts.append(archived[(check['obs_id'], digest)])
        for artifact_id in artifacts if read else ():
            row = host._db.execute('SELECT sha256, location FROM artifacts WHERE task_id=? AND artifact_id=?',
                                   (task_id, artifact_id)).fetchone()
            if row and row[0] == digest:
                data = (host.home / row[1]).read_bytes()
                break
        if read and data is None and check.get('checkout'):  # an unarchived working diff: read the checked checkout
            from .node_check import working_diff
            try:
                data = working_diff(check['checkout'])
            except Exception:  # noqa: BLE001 - reported below as a missing diff
                data = None
        out.append((check['obs_id'], check.get('output', 'change'), digest, data))
    return out


def _stamp(base, plan):
    return hashlib.sha256(json.dumps([base] + [[p['node_id'], p['diff_sha256']] for p in plan]).encode()).hexdigest()[:12]


def _path_stamp(stamp, node):
    """The worktree folder's stamp: the merge stamp, changed by each reopen (the node's ``checks_after`` generation),
    so a reopened node gets a separate worktree for its new attempt."""
    generation = node.get('checks_after')
    if not generation:
        return stamp
    return hashlib.sha256(f'{stamp}:{generation}'.encode()).hexdigest()[:len(stamp)]


def merge_plan(host, task_id, node_id, base, read=True, nodes=None):
    """(plan, stamp): the accepted diffs of the node's done ancestors in topological order and their identity."""
    from .taskgraph import plan_get
    nodes = nodes if nodes is not None else plan_get(host, task_id)['nodes']
    by_id = {n['node_id']: n for n in nodes}
    plan, resolved = [], set()
    for key in ancestors(nodes, node_id):
        for obs_id, output, digest, data in accepted_diffs(host, task_id, by_id[key], read=read):
            plan.append(dict(node_id=key, check=obs_id, output=output, diff_sha256=digest, data=data))
        resolved |= resolved_by(host, task_id, by_id[key])
    # A done join that resolved a merge conflict built its accepted work on the diffs that applied, with the
    # conflicting ones resolved by its worker: below it those diffs are replaced by the join's own, never replayed.
    plan = [p for p in plan if (p['node_id'], p['diff_sha256']) not in resolved]
    return plan, _stamp(base, plan)


def resolved_by(host, task_id, node):
    """``{(node_id, diff_sha256)}`` a done node left unmerged and resolved in its own accepted work (its latest
    node_merge record that merged), else empty."""
    if node.get('state') != 'done':  # any node whose worktree left diffs unmerged for its worker to resolve
        return set()
    merged = [r for r in merge_records(host, task_id, node['node_id']) if r.get('outcome') == 'merged']
    if not merged or not merged[-1].get('resolving'):
        return set()
    return {(u['node_id'], u['diff_sha256']) for u in merged[-1].get('unmerged') or []}


def merge_failure(host, task_id, node_id, values):
    from .scheduler import host_record
    return host_record(host, task_id, MERGE_KIND, dict(values, node_id=node_id, outcome='conflict'),
                       by='controller', module='jiuwenswarm.factory.parallel',
                       limitations='Host record: the accepted predecessor diffs did not combine; the node did not dispatch.')


def merge_records(host, task_id, node_id=None):
    from .scheduler import _host_records
    return [dict(values, obs_id=obs_id) for obs_id, values, _ in _host_records(host, task_id, MERGE_KIND)
            if node_id is None or values.get('node_id') == node_id]


def merge_failures(host, task_id, node_id=None):
    return [r for r in merge_records(host, task_id, node_id) if r.get('outcome') == 'conflict']


def open_conflict(host, task_id, node_id, node=None):
    """The node's merge conflict record while it still decides the node, else None: the node's latest node_merge
    record is a conflict, the node is not done, running, held or retired, and its done ancestors' accepted diffs are
    still the ones that conflicted (a reopened or changed predecessor, or a revised final, ends it)."""
    from .taskgraph import plan_get
    nodes = plan_get(host, task_id)['nodes']
    node = node or next((n for n in nodes if n['node_id'] == node_id), None)
    if node is None or node['state'] in {'done', 'cancelled', 'superseded', 'running'} or node.get('hold'):
        return None
    mine = merge_records(host, task_id, node_id)
    if not mine or mine[-1].get('outcome') != 'conflict':
        return None
    last = mine[-1]
    if merge_plan(host, task_id, node_id, last.get('base'), read=False, nodes=nodes)[1] != last.get('stamp'):
        return None
    if resolving(host, task_id, node_id, last.get('stamp'), node=node):
        return None
    return last


def resolving(host, task_id, node_id, stamp, node=None):
    """The merge conflict (same stamp) the node's current final was revised after, if any: the join then runs with
    the diffs that apply and the conflicting ones handed to its worker to resolve."""
    from .scheduler_actions import revisions
    conflicts = {r['obs_id'] for r in merge_failures(host, task_id, node_id) if r.get('stamp') == stamp}
    if not conflicts:
        return None
    if node is None:
        from .taskgraph import plan_get
        node = next(n for n in plan_get(host, task_id)['nodes'] if n['node_id'] == node_id)
    for item in reversed(revisions(host, task_id, node_id)):
        if item.get('failed_check') in conflicts and item.get('digest') == node.get('final_contract'):
            return item['failed_check']
    return None


REGISTRY = ('cleanup', 'registry.jsonl')


def _register(home, path, task_id, node_id):
    """One line in <home>/cleanup/registry.jsonl so the cleanup tool can find the worktree."""
    import time
    folder = Path(home) / REGISTRY[0]
    folder.mkdir(parents=True, exist_ok=True)
    with (folder / REGISTRY[1]).open('a', encoding='utf-8') as out:
        out.write(json.dumps(dict(kind='worktree', path=str(path), task_id=task_id, node_id=node_id,
                                  created=time.time())) + '\n')


def worktree_root(home):
    return Path(home) / 'node-worktrees'


def branch_identifier(node):
    """Extract a stable branch identifier from `node['branch']` (dict with `hypothesis` or string), or None."""
    import re
    branch = node.get('branch')
    raw = None
    if isinstance(branch, dict):
        raw = branch.get('hypothesis') or branch.get('branch_id') or branch.get('name')
    elif isinstance(branch, str):
        raw = branch
    if isinstance(raw, str) and raw.strip():
        safe = re.sub(r'[^A-Za-z0-9._-]+', '-', raw.strip()).strip('-')
        if safe:
            return f'{safe[:64]}-{hashlib.sha256(raw.strip().encode()).hexdigest()[:20]}'
    return None


def worktree_key(node):
    """Identify a node's isolated worktree using the existing `branch` field when present."""
    return branch_identifier(node) or node['node_id']


def _candidate_path(root, task_id, node, stamp, resolve):
    suffix = f'-{_path_stamp(stamp, node)}' + ('-resolve' if resolve else '')
    identifier = branch_identifier(node)
    if identifier:
        # Reattach a retained old-format worktree only when its registration owns the node.
        from .cleanup import registry

        legacy_prefix = identifier.rsplit('-', 1)[0]
        legacy = root / task_id / (legacy_prefix + suffix)
        if (legacy / '.git').exists() and any(
                row.get('task_id') == task_id and row.get('node_id') == node['node_id']
                and row.get('path') == str(legacy) for row in registry(root.parent)):
            return legacy
    return root / task_id / (worktree_key(node) + suffix)


def assigned_worktree(host, task_id, node, base):
    """Locate the registered worktree for the current node attempt without creating it."""
    from .cleanup import registry

    node_id = node['node_id']
    _, stamp = merge_plan(host, task_id, node_id, base, read=False)
    path = _candidate_path(worktree_root(host.home), task_id, node, stamp,
                           resolving(host, task_id, node_id, stamp, node=node))
    if any(row.get('kind') == 'worktree' and row.get('task_id') == task_id
           and row.get('node_id') == node_id and row.get('path') == str(path) for row in registry(host.home)):
        return path
    return None


def retained_work_digest(host, task_id, task, node, nodes):
    """Fingerprint a bounded, meaningful dirty checkout without editing its index or state."""
    source = task.get('source') or {}
    if not source.get('pre_integration_commit'):
        return None
    _, stamp = merge_plan(host, task_id, node['node_id'], source['pre_integration_commit'], read=False, nodes=nodes)
    resolve = resolving(host, task_id, node['node_id'], stamp)
    root = worktree_root(host.home).resolve()
    checkout = _candidate_path(root, task_id, node, stamp, resolve)
    if checkout.is_symlink() or not (checkout / '.git').is_file():
        return None
    checkout = checkout.resolve()
    if not checkout.is_relative_to(root / task_id):
        return None
    try:
        result = subprocess.run(
            ['git', '-C', str(checkout), '-c', 'core.fsmonitor=false', 'status',
             '--porcelain=v1', '-z', '--no-renames', '--untracked-files=all'],
            env=dict(os.environ, GIT_OPTIONAL_LOCKS='0'), capture_output=True, timeout=5, check=True)
        entries = result.stdout.split(b'\0')[:-1]
        if not 0 < len(entries) <= 128 or len(result.stdout) > 64 * 1024:
            return None
        fingerprints = {}
        remaining = 4 * 1024 * 1024
        for entry in entries:
            relative = Path(os.fsdecode(entry[3:]))
            path = checkout / relative
            if relative.is_absolute() or not path.resolve().is_relative_to(checkout):
                return None
            try:
                attrs = path.lstat()
            except FileNotFoundError:
                fingerprints[str(relative)] = None
                continue
            if not stat.S_ISREG(attrs.st_mode) or attrs.st_size > min(remaining, 1024 * 1024):
                return None
            with path.open('rb') as stream:
                contents = stream.read(min(remaining, 1024 * 1024) + 1)
            if len(contents) != attrs.st_size:
                return None
            remaining -= len(contents)
            fingerprints[str(relative)] = [bool(attrs.st_mode & stat.S_IXUSR), hashlib.sha256(contents).hexdigest()]
        return hashlib.sha256(json.dumps(fingerprints, sort_keys=True, ensure_ascii=True).encode()).hexdigest()
    except (OSError, RuntimeError, subprocess.SubprocessError, ValueError):
        return None  # unavailable, out-of-scope or concurrently removed work is not a recovery candidate


def _rejected_diff(host, task_id, failed, checks):
    """Locate immutable patch bytes for the exact diff identity submitted to the failed review."""
    from .node_check import _sha
    from .store import NotFound, PersistenceFailed

    if failed.get('kind') == 'diff':
        receipts = [(failed, failed.get('source_artifacts', []))]
    else:
        candidates = {failed['candidates'][name] for name, subject in failed.get('subjects', {}).items()
                      if subject['kind'] == 'diff' and name in failed.get('candidates', {})}
        if len(candidates) != 1:
            return None  # no single patch to carry without choosing or combining outputs
        candidate, = candidates
        linked = {failed['obs_id'], *failed.get('signoffs', {}).values()}
        receipts = []
        for check in reversed(checks):
            if check.get('generation') != failed.get('generation') or check.get('state') != 'finished':
                continue
            if check.get('kind') == 'diff':
                receipts.append((check, check.get('source_artifacts', [])))
            if check['obs_id'] in linked:
                receipts.extend((diff, [diff['artifact_id']]) for diff in check.get('checked_diffs', {}).values()
                                if diff['artifact_id'] in check.get('source_artifacts', []))
        receipts = [(receipt, artifacts) for receipt, artifacts in receipts
                    if _sha(dict(kind='diff', head=receipt.get('head'), diff_sha256=receipt.get('diff_sha256')))
                    == candidate]
    for receipt, artifacts in receipts:
        for artifact_id in artifacts:
            try:
                artifact = host._get('artifacts', task_id, artifact_id)
                if (artifact['media_type'] == 'text/x-diff' and artifact['sha256'] == receipt.get('diff_sha256')
                        and 0 < artifact['size'] <= 4 * 1024 * 1024):
                    return receipt['head'], receipt['diff_sha256'], artifact_id, host.artifact_bytes(task_id, artifact_id)
            except (NotFound, PersistenceFailed):
                continue
    return None


def _carry_rejected_diff(host, task_id, node, root, checkout, path):
    """Seed a new attempt from a retained review subject before its first dispatch."""
    from .final_binding import frozen_binding
    from .node_check import checks_for
    from .scheduler import _host_records, host_record
    from .scheduler_actions import revisions

    node_id, generation = node['node_id'], node.get('checks_after')
    if not generation or path.is_symlink() or not path.resolve().is_relative_to(root.resolve() / task_id):
        return
    rev = next((r for r in reversed(revisions(host, task_id, node_id))
                if r.get('digest') == node.get('final_contract') and r.get('generation') == generation), None)
    if (not rev or any(v.get('revision') == rev['obs_id'] for _, v, _ in _host_records(host, task_id, CARRY_KIND))
            or frozen_binding(host, task_id, node_id)):
        return
    checks = checks_for(host, task_id, node_id)
    failed = next((row for row in checks if row['obs_id'] == rev['failed_check']), None)
    if not failed or failed.get('state') != 'finished' or failed.get('outcome') not in {'fail', 'error'}:
        return
    patch = _rejected_diff(host, task_id, failed, checks)
    if not patch:
        return
    head, digest, artifact, data = patch
    try:
        common = ('rev-parse', '--path-format=absolute', '--git-common-dir')
        if _git(path, *common).stdout != _git(checkout, *common).stdout:
            return
        if _git(path, 'rev-parse', 'HEAD^{tree}').stdout != _git(path, 'rev-parse', f'{head}^{{tree}}').stdout:
            return
        if _git(path, 'status', '--porcelain=v1', '--untracked-files=all', '--ignored=matching').stdout:
            return
        applied = subprocess.run(['git', '-C', str(path), 'apply', '--binary', '-'], input=data, capture_output=True)
        if applied.returncode:
            return
    except (OSError, subprocess.SubprocessError):
        return
    host_record(host, task_id, CARRY_KIND, dict(node_id=node_id, generation=generation, revision=rev['obs_id'],
                failed_check=failed['obs_id'], head=head, diff_sha256=digest, artifact_id=artifact),
                by='controller', module='jiuwenswarm.factory.parallel',
                limitations='Unverified draft copied from the failed attempt. The new generation requires fresh checks.')


def node_worktree(host, task_id, node_id, checkout, base, root=None):
    """The node's own git worktree ``<root>/<task>/<node>-<stamp>`` (root: <home>/node-worktrees), registered in
    <home>/cleanup/registry.jsonl: ``base`` plus every done ancestor's accepted diff, by digest, in topological
    order, committed so the node's own work is its working diff. Returns (path, None) or (None, failure record).

    A join whose final was revised after its merge conflict gets the diffs that apply; the conflicting ones are left
    in ``<path>.unmerged/`` for its worker to resolve. Replaying accepted patches records the resulting input
    commit, tree and predecessor receipts, including for a linear dependency."""
    from .taskgraph import plan_get
    root = Path(root) if root is not None else worktree_root(host.home)
    nodes = plan_get(host, task_id)['nodes']
    plan, stamp = merge_plan(host, task_id, node_id, base, nodes=nodes)
    resolve = resolving(host, task_id, node_id, stamp)
    node = next(n for n in nodes if n['node_id'] == node_id)
    path = _candidate_path(root, task_id, node, stamp, resolve)
    if (path / '.git').exists():
        if not resolve:
            _carry_rejected_diff(host, task_id, node, root, checkout, path)
        return path, None
    path.parent.mkdir(parents=True, exist_ok=True)
    _git(checkout, 'worktree', 'add', '--detach', str(path), base)
    _register(host.home, path, task_id, node_id)
    applied, unmerged = [], []
    for index, item in enumerate(plan):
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
        if problem and resolve and problem.startswith('does not apply'):
            keep = Path(str(path) + '.unmerged')
            keep.mkdir(exist_ok=True)
            (keep / f'{item["node_id"]}-{item["diff_sha256"][:12]}.diff').write_bytes(item['data'])
            unmerged.append(dict(record, problem=problem))
            continue
        if problem:
            _git(checkout, 'worktree', 'remove', '--force', str(path), check=False)
            return None, merge_failure(host, task_id, node_id, dict(
                base=base, stamp=stamp, applied=applied, failed=dict(record, problem=problem),
                remaining=[{k: p[k] for k in ('node_id', 'check', 'diff_sha256')} for p in plan[index + 1:]]))
        _git(path, 'commit', '-q', '--allow-empty', '-m', f'factory merge: {item["node_id"]} {item["output"]} '
             f'{item["diff_sha256"][:12]}')
        applied.append(record)
    if applied or unmerged or len(node.get('depends_on') or []) > 1:
        from .scheduler import host_record
        commit = _git(path, 'rev-parse', 'HEAD').stdout.strip()
        _git(checkout, 'update-ref', f'refs/factory/{task_id}/{node_id}', commit, check=False)
        host_record(host, task_id, MERGE_KIND, dict(
            node_id=node_id, outcome='merged', base=base, stamp=stamp, commit=commit,
            tree=_git(path, 'rev-parse', 'HEAD^{tree}').stdout.strip(), applied=applied, unmerged=unmerged, resolving=resolve, path=str(path)), by='controller', module='jiuwenswarm.factory.parallel',
            limitations='Host record: the accepted predecessor diffs combined into this commit for the node.')
    if not resolve:
        _carry_rejected_diff(host, task_id, node, root, checkout, path)
    return path, None


# -- the task's integrated result and worktree removal ------------------------------------------------

def _integrate_scope(host, task_id, checkout, base, root, nodes, sink, deps, ref, extra=None):
    from .scheduler import _host_records, host_record
    graph = nodes + [dict(node_id=sink, depends_on=list(deps), state='proposed')]
    plan, stamp = merge_plan(host, task_id, sink, base, nodes=graph)
    if not plan:
        return None
    branch_key = (extra or {}).get('branch_node_id')
    for obs_id, values, _ in _host_records(host, task_id, INTEGRATION_KIND):
        if values.get('stamp') == stamp and values.get('branch_node_id') == branch_key:
            return dict(values, obs_id=obs_id)
    root = Path(root) if root is not None else worktree_root(host.home)
    path = root / task_id / f'{sink}-{stamp}'
    if not (path / '.git').exists():
        path.parent.mkdir(parents=True, exist_ok=True)
        _git(checkout, 'worktree', 'add', '--detach', str(path), base)
        _register(host.home, path, task_id, None)
    _git(path, 'reset', '-q', '--hard', base)
    applied, failed = [], None
    for item in plan:
        record = {k: item[k] for k in ('node_id', 'check', 'output', 'diff_sha256')}
        ok = item['data'] is not None and hashlib.sha256(item['data']).hexdigest() == item['diff_sha256'] and \
            not subprocess.run(['git', '-C', str(path), 'apply', '--index', '--binary', '-'], input=item['data'],
                               capture_output=True).returncode
        if not ok:
            failed = record
            break
        _git(path, 'commit', '-q', '--allow-empty', '-m', f'factory integrate: {item["node_id"]} {item["output"]}')
        applied.append(record)
    values = dict(base=base, stamp=stamp, applied=applied, failed=failed)
    if extra:
        values.update(extra)
    if failed is None:
        commit = _git(path, 'rev-parse', 'HEAD').stdout.strip()
        data = subprocess.run(['git', '-C', str(path), 'diff', '--binary', '--full-index', base, commit],
                              capture_output=True, check=True).stdout
        digest = hashlib.sha256(data).hexdigest()
        artifact = host.put_artifact(task_id, f'integrated-{digest[:16]}', data, 'text/x-diff', None)
        _git(checkout, 'update-ref', ref, commit, check=False)
        values.update(commit=commit, ref=ref, diff_sha256=digest,
                      artifact_id=artifact['artifact_id'])
    _git(checkout, 'worktree', 'remove', '--force', str(path), check=False)
    return host_record(host, task_id, INTEGRATION_KIND, values, by='controller', module='jiuwenswarm.factory.parallel',
                       limitations='Host record: the done nodes\' accepted diffs combined on the source base.')


def integrate(host, task_id, checkout, base, root=None, *, target_node_id=None):
    """The task's integrated result: ``base`` plus the accepted diffs of every done node in topological order, as
    one commit (``refs/factory/<task>/integrated`` in the owned checkout) and one diff archived by digest, recorded
    as ``node_integration``. Build and delivery take the task's change from there. None when no node has an
    accepted diff; the same set of diffs is integrated once.

    When ``target_node_id`` is specified, or when multiple ``deliver`` leaves exist in a multi-delivery graph,
    integration is scoped to each branch's ancestors (under ``refs/factory/<task>/integrated/<branch>``) so
    mutually exclusive candidate branches are never merged into one conflicting ``@integrated`` commit."""
    from .taskgraph import plan_get
    nodes = plan_get(host, task_id)['nodes']
    if target_node_id is not None:
        sink = f'@integrated-{target_node_id}'
        ref = f'refs/factory/{task_id}/integrated/{target_node_id}'
        return _integrate_scope(host, task_id, checkout, base, root, nodes, sink, [target_node_id], ref,
                                extra={'branch_node_id': target_node_id})

    depended = {d for n in nodes for d in (n.get('depends_on') or [])}
    deliver_leaves = [n for n in nodes if n.get('kind') == 'deliver' and n['node_id'] not in depended]
    if len(deliver_leaves) > 1:
        branches = {}
        last = None
        for leaf in deliver_leaves:
            lid = leaf['node_id']
            rec = _integrate_scope(
                host, task_id, checkout, base, root, nodes,
                f'@integrated-{lid}', [lid], f'refs/factory/{task_id}/integrated/{lid}',
                extra={'branch_node_id': lid, 'multi_delivery': True},
            )
            if rec is not None:
                branches[lid] = rec
                last = rec
        if not branches:
            return None
        return dict(last, multi_delivery=True, branches=branches)

    sink = '@integrated'
    ref = f'refs/factory/{task_id}/integrated'
    return _integrate_scope(host, task_id, checkout, base, root, nodes, sink, [n['node_id'] for n in nodes], ref)


def integration(host, task_id, *, branch_node_id=None):
    """The latest integrated result of the task (see integrate) with a commit, or None."""
    from .scheduler import _host_records
    found = [dict(v, obs_id=o) for o, v, _ in _host_records(getattr(host, '_store', host), task_id, INTEGRATION_KIND)
             if v.get('commit') and (branch_node_id is None or v.get('branch_node_id') == branch_node_id)]
    return found[-1] if found else None


def remove_node_worktrees(store, task_id, node_ids=None, *, all_idle=False):
    """Remove the per-node worktrees of ``task_id`` (only those of ``node_ids`` when given) whose node is done,
    cancelled or superseded; with ``all_idle`` (a finished task) also those of other nodes. Never the worktree of a
    running node or of one with a queued or running job. A done node's accepted diff that is only readable from its
    worktree is archived by digest first. ``git worktree remove --force`` then ``git worktree prune``; a worktree
    already gone is fine. Returns the removed paths."""
    import shutil
    from .taskgraph import plan_get
    host = getattr(store, '_store', store)
    folder = worktree_root(host.home) / task_id
    if not folder.is_dir():
        return []
    source = host.get_task(task_id).get('source') or {}
    owned = host.home / 'agent-workspace' / source['subpath'] if source.get('subpath') else None
    nodes = {n['node_id']: n for n in plan_get(host, task_id)['nodes']}
    from .cleanup import registry
    owners = {row['path']: row['node_id'] for row in registry(host.home)
              if row.get('task_id') == task_id and row.get('node_id') and row.get('path')}
    removed = []
    for path in sorted(folder.iterdir()):
        if not path.is_dir() or path.name.endswith('.unmerged'):
            continue
        key = owners.get(str(path), path.name.removesuffix('-resolve').rsplit('-', 1)[0])
        node = nodes.get(key)
        if node_ids is not None and key not in node_ids:
            continue
        if node is not None:
            if node['state'] == 'running' or node_attempts_active(host, task_id, key, {'queued', 'running'}):
                continue
            if node['state'] not in {'done', 'cancelled', 'superseded'} and not all_idle:
                continue
            if node['state'] == 'done':
                _archive(host, task_id, node)
        elif not all_idle and not key.startswith('@'):
            continue  # not a node of the plan now: left for a finished task (all_idle) or the cleanup tool
        repo = owned if owned is not None and owned.exists() else path
        _git(repo, 'worktree', 'remove', '--force', str(path), check=False)
        if path.exists():
            shutil.rmtree(path, ignore_errors=True)
        shutil.rmtree(Path(str(path) + '.unmerged'), ignore_errors=True)
        removed.append(str(path))
    if owned is not None and owned.exists():
        _git(owned, 'worktree', 'prune', check=False)
    return removed


def _archive(host, task_id, node):
    """Archive by digest the accepted diffs of a done node that are only readable from its checkout."""
    from .scheduler import host_record
    from .node_check import checks_for
    archived = _archived(host, task_id, node['node_id'])
    sources = {c['obs_id']: c.get('source_artifacts') or [] for c in checks_for(host, task_id, node['node_id'])}
    for obs_id, output, digest, data in accepted_diffs(host, task_id, node):
        if data is None or (obs_id, digest) in archived or hashlib.sha256(data).hexdigest() != digest:
            continue
        if any((host._db.execute('SELECT sha256 FROM artifacts WHERE task_id=? AND artifact_id=?', (task_id, a))
                .fetchone() or [None])[0] == digest for a in sources.get(obs_id, [])):
            continue
        artifact = host.put_artifact(task_id, f'nodediff-{node["node_id"]}-{digest[:16]}', data, 'text/x-diff', None)
        host_record(host, task_id, ARCHIVE_KIND, dict(node_id=node['node_id'], check=obs_id, output=output,
                                                      diff_sha256=digest, artifact_id=artifact['artifact_id']),
                    by='controller', module='jiuwenswarm.factory.parallel',
                    limitations='Host record: an accepted working diff archived before its worktree was removed.')
