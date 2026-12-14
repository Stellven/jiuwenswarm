"""Final node contracts and dispatch bindings: what a preliminary-contracted node runs and is checked under.

The planner seeds the graph with PRELIMINARY node contracts. Before such a node runs, the scheduler agent
proposes a FINAL contract and control code admits it (``scheduler.finalize``): never weaker, recorded with its
change from the preliminary one, and pinned on the graph node by digest. This module is the one host resolver
every gate uses to ask "which final does this node run under, and is it still the current one?", and it freezes
the identities the node was dispatched against so a later change upstream cannot slip under a passing check.

Stable API (the scheduler, node checks and the task graph call these; keep the names and signatures):

``current_final(store, task_id, node_id) -> dict | None``
    The admitted final for this graph node, under the current preliminary contract (its digest matches) and the
    current reopen generation (admitted after the node's latest restart). ``None`` when the node has no
    preliminary contract (legacy) or no current admitted final. The dict carries ``node_id``, ``node_contract``,
    ``digest`` (of the final), ``preliminary_digest``, ``final`` (the contract node), ``check`` (the graph check
    it implies, ``node_contract.check_spec``), ``generation`` (graph revision of the admitting scheduler patch),
    ``reopen`` (the node's ``checks_after`` marker or ``None``) and ``record_id``.

``require_final(store, task_id, node_id, *, purpose: str) -> dict``
    Raises ``ValueError`` naming ``purpose`` when a node with a preliminary contract lacks a current admitted
    final, or when a contracted node's contract cannot be read (fail closed). Otherwise returns the
    ``current_final`` dict, or a legacy marker ``{"legacy": True, "node_id", "node_contract", "final": <the
    contract node or None>, "check": <node check or None>, "digest": None, "generation": None, "reopen"}`` for
    uncontracted nodes and contracts without ``stage: preliminary`` (they run as written).

``dispatch_binding(store, task_id, node_id, *, ccs_roots=None) -> dict``
    The identities a dispatch is frozen against: the final digest and generation, each dependency graph node
    with the accepted check id and output digest of every required output it cites, the contract inputs resolved
    against those actual dependencies (exactly one producer per input; an unresolved required input raises), the
    task source identity, the pinned contract digest, and the content digest of every selected capsule (bound
    CCs and output verifiers), computed the way the capsule release pins are (``ccv2.release_manifest_bytes``).
    ``binding["digest"]`` is the digest of the rest. Raises ``ValueError`` when the node cannot be bound (no
    current final, a dependency not done or without its accepted outputs, an ambiguous or missing producer).

``require_binding_current(store, task_id, node_id, binding: dict) -> None``
    Raises ``ValueError`` listing every bound identity that changed: another final or generation, a reopened
    dependency or a replaced accepted output, changed inputs or source, or capsule content drift (also when the
    capsule version string stayed the same).

Also: ``frozen_binding`` (the recorded binding of the current final, or None), ``freeze_binding`` (record it
once; afterwards require it current) and ``binding_record`` (a recorded binding by digest). Bindings are host
observations of kind ``node_dispatch_binding`` with a non-empty ``host_run``; agents cannot write those.
"""
from __future__ import annotations

import hashlib
import json
from pathlib import Path
import time

import yaml

FINAL_KIND = 'node_contract_final'
BINDING_KIND = 'node_dispatch_binding'
BINDING_FORMAT = 'factory.dispatch-binding/1'


def _sha(value):
    data = value if isinstance(value, bytes) else json.dumps(value, sort_keys=True, default=str).encode()
    return hashlib.sha256(data).hexdigest()


def _host(store):
    return getattr(store, '_store', store)


# ---- the admitted final ------------------------------------------------------------------------------------
def _finals(host, task_id):
    rows = host._db.execute('SELECT obs_id, "values" FROM observations WHERE task_id=? AND kind=? ORDER BY created, rowid',
                            (task_id, FINAL_KIND))
    return [dict(json.loads(values), record_id=obs_id) for obs_id, values in rows]


def _graph(host, task_id):
    from .taskgraph import plan_get
    return plan_get(host, task_id)


def _documents(task):
    """The task's node-contracts document, None for a task without one. Raises ValueError when unreadable."""
    from .node_contract import for_task
    if not task.get('contract_id'):
        return None
    try:
        return for_task(task)
    except FileNotFoundError as exc:
        raise ValueError(f'The task contract {task["contract_id"]} cannot be read: {exc}') from None
    except OSError as exc:
        raise ValueError(f'The task contract {task["contract_id"]} cannot be read: {exc}') from None


def _finalized_rev(graph, node_id):
    """Graph revision of the latest scheduler patch that finalized this node (0 when none)."""
    found = 0
    for event in graph.get('history', []):
        if event.get('origin') == 'scheduler' and any(c.get('node_id') == node_id
                                                    for c in (event.get('patch') or {}).get('finalize', [])):
            found = event['rev']
    return found


def resolve(host, task, node, graph=None, document=None, *, current_preliminary=True):
    """(legacy marker or current final or None, preliminary contract or None) for a graph node dict.

    Raises ValueError (fail closed) when a contracted node's contract cannot be read or names no node contract.
    ``current_preliminary=False`` (a node already done) accepts the final it closed under even when the
    preliminary contract text changed since: a revision does not take back finished work.
    """
    from .node_contract import check_spec, node as contract_node_of
    from .node_finalize import digest, is_preliminary
    name = node.get('node_contract')
    legacy = dict(legacy=True, node_id=node['node_id'], node_contract=name, final=None, check=node.get('check'),
                  digest=None, generation=None, reopen=node.get('checks_after'))
    pinned = node.get('final_contract')
    if not name and not pinned:
        return legacy, None
    if not current_preliminary and node['state'] == 'done' and not pinned:
        # A later text amendment can change the objective of future work. Finished
        # outputs still belong to the as-written contract captured at their dispatch.
        for binding in reversed(_bindings(host, task['task_id'], node['node_id'])):
            if 'as_written' in binding and binding['reopen'] == node.get('checks_after'):
                final = binding['as_written']
                if digest(final) != binding['final_digest'] or check_spec(final) != node['check']:
                    raise ValueError(f'Node {node["node_id"]}: the recorded dispatch contract differs from the accepted checks')
                return dict(legacy, final=final, check=check_spec(final), digest=binding['final_digest']), None
    if document is None and (name or (pinned and (task.get('constraints') or {}).get('contract_sha256'))):
        document = _documents(task)
    prelim = contract_node_of(document, name) if name else None
    if name and prelim is None:
        raise ValueError(f'Node {node["node_id"]}: the task contract has no node contract {name}')
    if pinned:
        from .scheduler import preliminary_for
        prelim = preliminary_for(task, node, document)
    elif not is_preliminary(prelim):
        if not prelim or 'ccs' not in prelim:
            return dict(legacy, final=prelim), None
        return dict(legacy, final=prelim, check=check_spec(prelim), digest=digest(prelim)), None
    else:
        return None, prelim
    prelim_digest = digest(prelim)
    matches = [r for r in _finals(host, task['task_id'])
               if r.get('node_id') == node['node_id'] and r.get('digest') == pinned
               and r.get('generation') == node.get('checks_after')
               and (r.get('preliminary_digest') == prelim_digest or not current_preliminary)
               and isinstance(r.get('final'), dict)
               and digest(r['final']) == pinned]
    if not matches:
        return None, prelim
    record = matches[-1]
    graph = graph if graph is not None else _graph(host, task['task_id'])
    return dict(node_id=node['node_id'], node_contract=name, digest=pinned, preliminary_digest=record.get('preliminary_digest'),
                final=record['final'], check=check_spec(record['final']), generation=_finalized_rev(graph, node['node_id']),
                reopen=node.get('checks_after'), record_id=record['record_id']), prelim


def _context(store, task_id, node_id):
    host = _host(store)
    task = host.get_task(task_id)
    graph = _graph(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if node is None:
        raise ValueError(f'No graph node {node_id}')
    return host, task, graph, node


def current_final(store, task_id, node_id):
    """The current admitted final of a preliminary-contracted node, else None (see the module doc)."""
    host, task, graph, node = _context(store, task_id, node_id)
    try:
        found, _ = resolve(host, task, node, graph)
    except ValueError:
        return None
    return None if found is None or found.get('legacy') else found


def require_final(store, task_id, node_id, *, purpose):
    """The current final (or a legacy marker); ValueError when a preliminary node has none (see the module doc)."""
    host, task, graph, node = _context(store, task_id, node_id)
    return require_for_node(host, task, node, purpose=purpose, graph=graph)


def require_for_node(host, task, node, *, purpose, graph=None, document=None):
    found, _ = resolve(host, task, node, graph, document)
    if found is None:
        raise ValueError(f'Node {node["node_id"]} has a preliminary node contract and no current admitted final '
                         f'contract; the scheduler finalizes it before {purpose}')
    return found


# ---- the dispatch binding ----------------------------------------------------------------------------------
def release_digest(folder, *, ccstore=None):
    """Use a stored release's verified identity, or hash a catalog source tree."""
    from jiuwenswarm.ccv2.ccv2 import Host, load, release_manifest_bytes, sha, tree_files
    try:
        folder = Path(folder).resolve()
        if ccstore is not None and folder.name == 'bundle' and folder.parent.parent == Path(ccstore).resolve() / 'releases':
            release = folder.parent.name
            Host.verified_release(Path(ccstore), release)
            return release
        return sha(release_manifest_bytes(load(folder / 'cc.yaml'), tree_files(folder)))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        raise ValueError(f'Cannot compute the release of {folder} from cc.yaml and its files: {exc}') from exc


def _capsules(final, check):
    from .node_check import outputs_of
    if check and 'ccs' in check:
        return [entry['cc'] for entry in check['ccs']]
    work = (final or {}).get('work') or {}
    ccs = list(work.get('bound_ccs') or [])
    if work.get('capability'):
        ccs.append(work['capability'].rpartition('.')[0])
    ccs.extend(entry['verifier'].rpartition('.')[0] for entry in outputs_of(check or {'outputs': []})
               if entry.get('verifier'))
    return list(dict.fromkeys(cc for cc in ccs if cc))


def _releases(store, ccs, ccs_roots=None, pins=None):
    from jiuwenswarm.ccv2.ccv2 import Host
    from .node_check import capsule_folder
    host = Host(store.home / 'ccstore')
    out = {}
    for cc in ccs:
        pin = None
        try:
            if pins is None:
                folder = str(capsule_folder(cc, ccs_roots).absolute())
                release = host.prepare(folder)
            else:
                record = pins.get(cc) or {}
                pin = record.get('release')
                if not pin or not record.get('folder'):
                    raise ValueError('no usable dispatch pin')
                folder, release = record['folder'], pin
            declaration, sealed = host.release(release)
            if pin and Path(folder).resolve() != sealed:
                try:
                    Path(folder).lstat()
                except FileNotFoundError:
                    pass  # the sealed release is sufficient after the source is removed
                else:
                    found = release_digest(folder, ccstore=host.store)
                    if found != pin:
                        raise ValueError(f'found {found}')
            if declaration['id'] != cc:
                raise ValueError(f'found capsule {declaration["id"]} in release {release}')
            out[cc] = dict(folder=folder, release=release, version=declaration['version'])
        except (ValueError, OSError, yaml.YAMLError) as exc:
            raise ValueError(f'capsule {cc} content: pinned {pin}, found invalid or missing release: {exc}') from exc
    return out


_RUN_IDENTITY_KEYS = frozenset({'task_id', 'node_id', 'generation', 'reopen', 'checks_after', 'record_id'})


def _strip_run_identity(value):
    if isinstance(value, dict):
        return {k: _strip_run_identity(v) for k, v in value.items() if k not in _RUN_IDENTITY_KEYS}
    if isinstance(value, list):
        return [_strip_run_identity(item) for item in value]
    return value


def _output_digest_only(value):
    if isinstance(value, dict):
        if 'entries' in value:
            return dict(
                digests=[entry.get('digest') for entry in value['entries']],
                stage_reached=value.get('stage_reached'),
            )
        return value.get('digest')
    return value


def _compat_digest(*, node, found, dependencies, inputs, source, contract_sha256, releases):
    final = found.get('final') if isinstance(found, dict) else None
    if isinstance(final, dict):
        final_content_digest = _sha(_strip_run_identity(final))
    elif isinstance(node.get('check'), dict):
        final_content_digest = _sha(_strip_run_identity(node['check']))
    else:
        final_content_digest = found.get('digest') if isinstance(found, dict) else None
    dep_digests = sorted(
        (
            dict(
                node_contract=dep.get('node_contract'),
                outputs={k: _output_digest_only(v) for k, v in sorted((dep.get('outputs') or {}).items())},
            )
            for dep in (dependencies or [])
        ),
        key=lambda item: (item['node_contract'] or '', json.dumps(item['outputs'], sort_keys=True)),
    )
    input_digests = {
        name: dict(source=val.get('source'), digest=_output_digest_only(val))
        for name, val in sorted((inputs or {}).items())
        if isinstance(val, dict)
    }
    payload = dict(
        operation=dict(kind=node.get('kind'), node_contract=node.get('node_contract')),
        final_content_digest=final_content_digest,
        dependency_output_digests=dep_digests,
        input_digests=input_digests,
        source_digest=source.get('digest') if isinstance(source, dict) else None,
        contract_sha256=contract_sha256,
        cc_releases={cc: pin.get('release') for cc, pin in sorted((releases or {}).items()) if isinstance(pin, dict)},
    )
    return _sha(payload)


def output_digest(check):
    """The identity of an accepted output: what its passing check pinned (diff, head, records, host findings)."""
    if 'node_verdict' in check:
        return _sha({k: check[k] for k in ('candidate_digest', 'node_verdict', 'cc_signoffs')})
    verifier = check.get('verifier') or {}
    return _sha({k: check.get(k) for k in ('kind', 'diff_sha256', 'head', 'found', 'refs', 'inputs_sha256')}
                | dict(sealed=verifier.get('sealed_artifact'), release=verifier.get('release'))
                | ({'file_digests': check['file_digests']} if check.get('file_digests') else {}))


def _bind(store, task_id, node_id, *, ccs_roots=None, pins=None):
    from jiuwenswarm.ccv2.ccv2 import Host
    from .contract import load_for_task
    from .node_contract import require_checker_runner
    from .node_check import (CheckError, SOURCE_VERIFIER, _require_active_release, accepted_entries, effective_spec,
                             grouped_entries, outputs_of, reached_stage, tool_entries)
    host, task, graph, node = _context(store, task_id, node_id)
    found = require_for_node(host, task, node, purpose='dispatch', graph=graph)
    spec = found['check'] or effective_spec(task, node) or {'outputs': []}
    entries = tool_entries(spec) if 'ccs' in spec else outputs_of(spec)
    source_cc = SOURCE_VERIFIER.rpartition('.')[0]
    if (pins is not None and source_cc not in pins and not (found['check'] or node.get('check'))
            and any(entry.get('verifier') == SOURCE_VERIFIER for entry in entries)):
        raise ValueError(f'The frozen dispatch lacks the {source_cc} release pin for its task-default source check. '
                         f'Cancel any running attempts, then run jiuwenswarm-factory --home <factory-home> reopen '
                         f'{task_id} {node_id} "Refresh task-default source verifier pin" and dispatch and check again.')
    releases = _releases(host, _capsules(found.get('final'), spec), ccs_roots, pins)
    tools = dict.fromkeys(entry['verifier'] for entry in entries if entry.get('verifier'))
    capsules = Host(host.home / 'ccstore') if tools else None
    for tool in tools:
        cc, _, capability = tool.rpartition('.')
        _require_active_release(releases[cc]['release'], capability)
        require_checker_runner(capsules, releases[cc]['release'], capability)
    nodes = {n['node_id']: n for n in graph['nodes']}
    dependencies = []
    for dep in node['depends_on']:
        other = nodes[dep]
        if other['state'] != 'done':
            raise ValueError(f'Node {node_id}: dependency {dep} is {other["state"]}; a dispatch binds accepted outputs only')
        spec = effective_spec(task, other)
        outputs = {}
        for output, entries in grouped_entries(spec).items():
            try:
                checks = accepted_entries(host, task_id, other, output)
            except CheckError as exc:
                if not entries[0].get('required', True):
                    continue
                raise ValueError(f'Node {node_id}: dependency {dep} has no accepted output {output}: {exc}') from None
            refs = [dict(check=c['obs_id'], digest=output_digest(c)) for c in checks]
            outputs[output] = refs[0] if len(refs) == 1 else dict(entries=refs, stage_reached=reached_stage(checks))
        dependencies.append(dict(node_id=dep, node_contract=other.get('node_contract'), outputs=outputs))
    contract_node = found.get('final') or {}
    inputs = {}
    declared = None
    for item in contract_node.get('inputs', []):
        source = item['from']
        if source.startswith('task:'):
            inputs[item['name']] = dict(source=source, digest=_sha(task.get(source[5:])))
        elif source.startswith('contract:'):
            if declared is None:
                try:
                    declared = load_for_task(task, task['contract_id']).get('inputs') or {}
                except (OSError, ValueError) as exc:
                    raise ValueError(f'Node {node_id}: contract inputs cannot be read: {exc}') from None
            if source[9:] not in declared:
                raise ValueError(f'Unresolved contract input {source}')
            inputs[item['name']] = dict(source=source, digest=_sha(declared[source[9:]]))
        else:
            producer, _, port = source.partition('.')
            matches = [d for d in dependencies if d['node_contract'] == producer]
            if len(matches) != 1:
                raise ValueError(f'Node {node_id}: input {item["name"]} needs exactly one dependency implementing '
                                 f'{producer}, found {len(matches)}')
            accepted = matches[0]['outputs'].get(port)
            if accepted is None:
                raise ValueError(f'Node {node_id}: input {item["name"]} ({source}) is not resolved to an accepted output')
            inputs[item['name']] = dict(source=source, node_id=matches[0]['node_id'], **accepted)
    constraints = task.get('constraints') or {}
    binding = dict(format=BINDING_FORMAT, task_id=task_id, node_id=node_id, node_contract=node.get('node_contract'),
                   final_digest=found.get('digest'), preliminary_digest=found.get('preliminary_digest'),
                   generation=found.get('generation'), reopen=node.get('checks_after'), dependencies=dependencies,
                   inputs=inputs, source=dict(digest=_sha(task.get('source'))) if task.get('source') is not None else None,
                   contract_sha256=constraints.get('contract_sha256'),
                   releases=releases)
    if found.get('legacy') and 'ccs' in (found.get('final') or {}):
        binding['as_written'] = found['final']
    binding['digest'] = _sha(binding)
    binding['compat_digest'] = _compat_digest(
        node=node, found=found, dependencies=dependencies, inputs=inputs,
        source=binding['source'], contract_sha256=binding['contract_sha256'], releases=releases,
    )
    return binding


def dispatch_binding(store, task_id, node_id, *, ccs_roots=None):
    """The identities frozen at dispatch (see the module doc)."""
    return _bind(store, task_id, node_id, ccs_roots=ccs_roots)


def require_binding_current(store, task_id, node_id, binding):
    """ValueError when any identity in ``binding`` changed since it was frozen (see the module doc)."""
    if (not isinstance(binding, dict) or binding.get('format') != BINDING_FORMAT
            or binding.get('node_id') != node_id or not isinstance(binding.get('releases'), dict)):
        raise ValueError(f'Node {node_id}: not a dispatch binding of this node')
    from .node_check import RetiredVerifier
    try:
        now = _bind(store, task_id, node_id, pins=binding['releases'])
    except RetiredVerifier:
        raise
    except ValueError as exc:
        raise ValueError(f'Node {node_id}: the dispatch binding is no longer current: {exc}') from None
    changed = []
    for field in ('final_digest', 'preliminary_digest', 'generation', 'reopen', 'source', 'contract_sha256'):
        if now.get(field) != binding.get(field):
            changed.append(field)
    before = {d['node_id']: d for d in binding.get('dependencies', [])}
    after = {d['node_id']: d for d in now['dependencies']}
    for dep in sorted(set(before) | set(after)):
        if before.get(dep) != after.get(dep):
            changed.append(f'dependency {dep}')
    for name in sorted(set(binding.get('inputs') or {}) | set(now['inputs'])):
        if (binding.get('inputs') or {}).get(name) != now['inputs'].get(name):
            changed.append(f'input {name}')
    for cc in sorted(set(binding.get('releases') or {}) | set(now['releases'])):
        was, is_ = (binding.get('releases') or {}).get(cc) or {}, now['releases'].get(cc) or {}
        if was.get('release') != is_.get('release'):
            changed.append(f'capsule {cc} content: pinned {was.get("release")}, found {is_.get("release")}')
    if changed:
        raise ValueError(f'Node {node_id}: the dispatch binding is no longer current; changed: ' + ', '.join(changed))


# ---- recorded bindings -------------------------------------------------------------------------------------
def _bindings(host, task_id, node_id):
    rows = host._db.execute('SELECT "values", host_run FROM observations WHERE task_id=? AND kind=? ORDER BY created, rowid',
                            (task_id, BINDING_KIND))
    out = []
    for values, host_run in rows:
        values, host_run = json.loads(values), json.loads(host_run or '{}')
        if host_run and values.get('node_id') == node_id:
            out.append(values)
    return out


def binding_record(store, task_id, node_id, digest):
    """The recorded host binding of this node with ``digest``, or None."""
    return next((b for b in reversed(_bindings(_host(store), task_id, node_id)) if b.get('digest') == digest), None)


def frozen_binding(store, task_id, node_id):
    """The binding recorded for the node's current final, generation and reopen marker, or None."""
    host, task, graph, node = _context(store, task_id, node_id)
    found = require_for_node(host, task, node, purpose='dispatch', graph=graph)
    for binding in reversed(_bindings(host, task_id, node_id)):
        if (binding.get('final_digest'), binding.get('generation'), binding.get('reopen')) == \
                (found.get('digest'), found.get('generation'), node.get('checks_after')):
            return binding
    return None


def freeze_binding(store, task_id, node_id, *, ccs_roots=None, by='host', expected_releases=None):
    """Record the dispatch binding once per final generation; afterwards require it current and return it."""
    frozen = frozen_binding(store, task_id, node_id)
    if frozen is not None:
        require_binding_current(store, task_id, node_id, frozen)
    binding = frozen if frozen is not None else dispatch_binding(store, task_id, node_id, ccs_roots=ccs_roots)
    if expected_releases is not None and expected_releases != {
        cc: pin['release'] for cc, pin in binding['releases'].items()
    }:
        raise ValueError(f'Node {node_id}: capsule release changed after finalization')
    if frozen is not None:
        return frozen
    host = _host(store)
    now = time.time()
    record = dict(obs_id=f'{task_id}:binding:{node_id}:{binding["digest"][:16]}', task_id=task_id, source_artifacts=[],
                  kind=BINDING_KIND, values=binding, error={}, host_run=dict(by=by), confidence=None,
                  limitations='Identities a node was dispatched against; it starts no work and accepts no output.',
                  created=now)
    if host._db.in_transaction:
        exists = host._db.execute('SELECT 1 FROM observations WHERE task_id=? AND obs_id=?',
                                  (task_id, record['obs_id'])).fetchone()
        if not exists:
            host._insert('observations', record)
    else:
        with host._transaction():
            exists = host._db.execute('SELECT 1 FROM observations WHERE task_id=? AND obs_id=?',
                                      (task_id, record['obs_id'])).fetchone()
            if not exists:
                host._insert('observations', record)
    return binding
