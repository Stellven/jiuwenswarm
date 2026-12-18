"""Host-direct execution for deterministic non-agent CCs and custody delivery nodes.

Not all CCs need an agent turn: coding/research CCs benefit from agent builders, while
deterministic operations (cross-run read-only inspect reuse, verified source-diff delivery
to Lab Manager) execute directly in host Python. Reused map candidates retain the task's contracted reviews.
"""
from __future__ import annotations

import asyncio
import tempfile
from contextvars import ContextVar
from pathlib import Path


def plan_matrix_batch(slots, **exploration):
    """Plan an opted-in batch from sealed Actor options and prior Lab measurements."""
    from .scheduler import plan_matrix_batch

    return plan_matrix_batch(slots, **exploration)


def compose_matrix(base_repo, base_ref, combos, worktree_root, *, enqueue=None):
    """Compose the planned batch and hand clean variants to the caller's native queue.

    The host supplies enqueue(result, *, idem_key) to dispatch through its existing
    admitted Builder/Lab workflow. The callback receives the committed checkout
    and launch settings. It must use the variant key for replay in its queue
    scope and retain the checkout until its consumer has captured the source.
    A failed candidate is returned with its conflict receipt and is never queued.
    """
    from .variant_matrix import _rev, compose_variant_tree

    combos = tuple(combos)
    if not combos:
        return []
    base = _rev(base_repo, f'{base_ref}^{{commit}}')
    root = Path(worktree_root).resolve()
    root.mkdir(parents=True, exist_ok=True)
    batch = []
    # The reservation prevents concurrent batches from choosing the same name.
    # Keep checkouts as direct children so Factory's worktree cleanup can find them.
    with tempfile.TemporaryDirectory(prefix='matrix-', dir=root) as reservation:
        prefix = Path(reservation).name
        for index, combo in enumerate(combos):
            result = compose_variant_tree(base_repo, base, combo, root / f'{prefix}-{index}')
            batch.append(dict(
                composition=result,
                queued=enqueue(result, idem_key=result.variant_id) if enqueue is not None and result.ok else None,
            ))
    return batch


def enqueue_matrix_build(host, task_id, node_id, request, result, *, idem_key):
    """Dispatch a clean variant to an admitted Builder node using its usual limits.

    Pass this as the enqueue callback (bound to the task, build node and build
    request). Compose against the task's pinned source with worktree_root set to
    parallel.worktree_root(host.home) / task_id. The build request supplies the
    operator's normal toolchain inputs. Launch settings travel in the matrix
    result for the subsequent Lab task, where the Lab contract validates them.
    """
    from . import scheduler
    from .builder import Builder
    from .parallel import _register, worktree_root
    from .store import ScopeDenied
    from .variant_matrix import _git, _rev

    task = host.get_task(task_id)
    if not {'workspace.write', 'process.exec'} <= set(task.get('allowed_effects', ())):
        raise ScopeDenied('Matrix builds require workspace.write and process.exec')
    if not result.ok or idem_key != result.variant_id or not node_id:
        raise ValueError('Matrix build requires a clean, identified variant and a build node')
    source = task['source']
    owned = host.home / 'agent-workspace' / source['subpath']
    path = result.worktree_dir
    if (path.parent != worktree_root(host.home) / task_id
            or result.base_commit != _rev(owned, f'{source["pre_integration_commit"]}^{{commit}}')
            or _rev(path, 'HEAD^{tree}') != result.tree
            or _rev(path, 'HEAD') != result.commit):
        raise ValueError('Matrix build requires a committed worktree of the pinned task source')

    def common_git_dir(checkout):
        return _git(checkout, 'rev-parse', '--path-format=absolute', '--git-common-dir').stdout.decode().strip()

    if common_git_dir(path) != common_git_dir(owned):
        raise ScopeDenied('Matrix worktree must share the task-owned Git metadata')
    key = f'matrix:{node_id}:{idem_key}'
    build = dict(request, source=dict(path=str(path), commit=result.commit))
    with scheduler.admitted(host, task_id, 'builder.submit', dict(node_id=node_id, request=build, idem_key=key)):
        # Replay using the original source path because Builder fingerprints it.
        previous = next((row for _, row, _ in scheduler._host_records(host, task_id, 'matrix_build_source')
                         if row['key'] == key), None)
        if previous:
            if previous['tree'] != result.tree or previous['commit'] != result.commit:
                raise ValueError('Retained matrix build differs from the composed variant')
            build['source']['path'] = previous['path']
            if path != Path(previous['path']):
                _register(host.home, path, task_id, node_id)
        else:
            _register(host.home, path, task_id, node_id)
            scheduler.host_record(host, task_id, 'matrix_build_source',
                                  dict(key=key, path=str(path), tree=result.tree, commit=result.commit),
                                  by='scheduler', module=__name__,
                                  limitations='Source worktree reserved for Builder submission.')
        return Builder(host).submit(task_id, build, key, node_id=node_id,
                                    host_worktree=Path(build['source']['path']))


def _archived_source_identity(host, task_id, measurement):
    """Resolve the accepted patch's tree without staging the live checkout."""
    import hashlib
    import os
    import subprocess
    import tempfile

    checkout, base, digest = (measurement.get(key) for key in ('checkout', 'head', 'diff_sha256'))
    if not (checkout and base and digest and measurement.get('key')):
        return None
    artifact_id = f'node-check-{measurement["key"][:24]}-diff'
    if artifact_id not in measurement.get('source_artifacts', ()):
        return None
    from .store import NotFound
    try:
        patch = host.artifact_bytes(task_id, artifact_id)
        if hashlib.sha256(patch).hexdigest() != digest:
            return None
        with tempfile.TemporaryDirectory(prefix='accepted-patch-') as tmp:
            env = dict(os.environ, GIT_INDEX_FILE=str(Path(tmp) / 'index'))
            git = ['git', '-C', checkout]
            kwargs = dict(env=env, check=True, capture_output=True)
            subprocess.run([*git, 'read-tree', base], **kwargs)
            subprocess.run([*git, 'apply', '--cached', '--binary', '-'], input=patch, **kwargs)
            tree = subprocess.run([*git, 'write-tree'], **kwargs).stdout.decode('ascii').strip()
    except (NotFound, OSError, subprocess.SubprocessError):
        return None
    return dict(checkout=checkout, base_commit=base, head_tree=tree, diff_sha256=digest)


def _upstream_diff_receipt(host, task_id, node):
    """Use the exact source identity from a current accepted Source Workbench check."""
    from .node_check import CheckError, accepted_groups, accepted_tool_receipts
    from .taskgraph import plan_get

    receipts = {}
    for parent in plan_get(host, task_id)['nodes']:
        if parent['node_id'] not in node.get('depends_on', ()) or parent['state'] != 'done':
            continue
        try:
            for output, checks in accepted_groups(host, task_id, parent, kind='diff'):
                verified = set()
                for check in accepted_tool_receipts(host, task_id, parent, output):
                    verifier = check.get('verifier') or {}
                    source = verifier.get('source_receipt')
                    checkout = check.get('checkout') or checks[0].get('checkout')
                    if verifier.get('passed') and source and checkout:
                        key = (checkout, source['base_commit'], source['head_tree'], source['diff_sha256'])
                        receipts[key] = dict(source, checkout=checkout)
                        verified.add((checkout, source['base_commit'], source['diff_sha256']))
                for check in checks:
                    subject = (check.get('checkout'), check.get('head'), check.get('diff_sha256'))
                    if subject in verified:
                        continue
                    if identity := _archived_source_identity(host, task_id, check):
                        key = tuple(identity[k] for k in ('checkout', 'base_commit', 'head_tree', 'diff_sha256'))
                        receipts[key] = identity
        except CheckError:
            return None
    return next(iter(receipts.values())) if len(receipts) == 1 else None


def _materialized_delivery_source(host, task, node):
    """Replay the accepted source ancestry when nodes use separate worktrees."""
    import hashlib

    from .lab_build import _git
    from .parallel import merge_records, node_worktree

    source = task['source']
    base = source['pre_integration_commit']
    checkout = host.home / 'agent-workspace' / source['subpath']
    path, failure = node_worktree(host, task['task_id'], node['node_id'], checkout, base)
    if failure:
        raise ValueError('The accepted source ancestry could not be materialized cleanly')
    materialized = next((row for row in reversed(merge_records(host, task['task_id'], node['node_id']))
                         if row.get('path') == str(path)), None)
    tree = _git(path, 'rev-parse', 'HEAD^{tree}')
    if not materialized or materialized.get('unmerged') or tree != materialized.get('tree'):
        raise ValueError('The delivery tree differs from the recorded source ancestry')
    diff = _git(path, 'diff', '--binary', '--full-index', '--no-renames', base, tree, binary=True)
    if not diff:
        raise ValueError('The materialized delivery has no source change')
    return dict(checkout=str(path), base_commit=base, head_tree=tree, diff_sha256=hashlib.sha256(diff).hexdigest())


# Only the controller for the current managed wave can offer a prior map. This
# context also follows asyncio.to_thread into the parallel scheduler's Store.
_wave_inspect = ContextVar('wave_inspect', default=None)


def _inspect_key(task, binding):
    from .reuse import operation_compat_key

    # An isolated batch prepends its task ID to the checkout. Neither that
    # directory nor the batch-specific contract hash identifies source bytes.
    source = dict(task['source'])
    base = source.pop('pre_integration_commit')
    source['subpath'] = source['subpath'].removeprefix(task['task_id'] + '/')
    repo = (task.get('operator_labels') or {}).get('source_repository')
    inputs = {name: item for name, item in binding['inputs'].items() if item['source'] != 'task:source'}
    return operation_compat_key('inspect', source_digest=base,
                                 input_digests=dict(source=source, repo=repo, inputs=inputs),
                                 cc_releases={cc: pin['release'] for cc, pin in binding['releases'].items()})


def _accepted_map(host, task_id):
    from .final_binding import frozen_binding, require_binding_current
    from .node_check import accepted_output
    from .taskgraph import plan_get

    node = next((n for n in plan_get(host, task_id)['nodes'] if n['node_id'] == 'inspect_engine'), None)
    if not node or node['state'] != 'done' or node['kind'] != 'inspect' or node['depends_on']:
        return None
    receipt = accepted_output(host, task_id, node, 'engine_map')
    rows = [host.read(task_id, ref) for ref in receipt['found']['evidence_ids']]
    task = host.get_task(task_id)
    base = task['source']['pre_integration_commit']
    if not any(row.get('kind') == 'engine_map' for row in rows):
        return None
    for row in rows:
        if row.get('obs_id') == 'gui-cuda-op-profile':
            continue
        values = row.get('values') or {}
        if (row.get('kind') not in {'engine_map', 'inspector.inspect'} or row['error']
                or values.get('node_id') != 'inspect_engine' or values.get('attempt_id')):
            return None
        if row['kind'] == 'inspector.inspect':
            source = values.get('source') or {}
            if source.get('commit') != base or source.get('dirty') or 'image' in values:
                return None
    binding = frozen_binding(host, task_id, 'inspect_engine')
    require_binding_current(host, task_id, 'inspect_engine', binding)
    return _inspect_key(task, binding), receipt, rows


class _InspectionObserver:
    """Share one Store callback across overlapping runs, regardless of exit order."""

    def __init__(self, previous):
        self.previous = previous
        self.by_task = {}

    def __call__(self, task_id):
        for publish in self.by_task.get(task_id, ()):
            publish()
        if self.previous is not None:
            self.previous(task_id)


class WaveInspections:
    """Single flight until inspect_engine commits, independent of later work."""

    def __init__(self):
        self._locks = {}
        self._producers = {}

    async def run(self, ctrl, task_id):
        from .requirements import is_pinned_commit_sha
        from .reuse import record_reusable_outcome
        from .store import Store

        host = getattr(ctrl, 'store', None)
        if not isinstance(host, Store):
            return await ctrl.run(task_id)
        base = (host.get_task(task_id).get('source') or {}).get('pre_integration_commit')
        if not is_pinned_commit_sha(base):
            return await ctrl.run(task_id)

        lane = host.home, base
        lock = self._locks.setdefault(lane, asyncio.Lock())
        await lock.acquire()
        producers = self._producers.setdefault(lane, {})
        loop = asyncio.get_running_loop()
        waiting = True

        def release():
            nonlocal waiting
            if waiting:
                waiting = False
                lock.release()

        def publish():
            if not waiting or scope['submitted']:
                return
            try:
                result = _accepted_map(host, task_id)
                if result:
                    key, receipt, _ = result
                    record_reusable_outcome(host, key, 'inspect', task_id, 'inspect_engine',
                                            receipt['node_verdict'], 'succeeded',
                                            metadata=dict(evidence_ids=receipt['found']['evidence_ids']))
                    producers[key] = task_id
                    release()
            except Exception:
                # Caching must never change the result of a committed patch.
                release()

        # Keep the reservation through dispatch discovery. A miss for a changed
        # release or reopened node elects this batch as the replacement producer.
        # Only the loop mutates the lock, including hits reported by worker threads.
        scope = dict(home=host.home, task_id=task_id, producers=producers.copy(),
                     grants=getattr(ctrl, 'grants', ()), submitted=set(),
                     hit=lambda: loop.call_soon_threadsafe(release))
        observer = getattr(host, 'plan_committed', None)
        if not isinstance(observer, _InspectionObserver):
            host.plan_committed = observer = _InspectionObserver(observer)
        listeners = observer.by_task.setdefault(task_id, [])
        listeners.append(publish)
        token = _wave_inspect.set(scope)
        try:
            result = await ctrl.run(task_id)
            publish()  # A worker may have committed the closure through its own Store.
            return result
        finally:
            _wave_inspect.reset(token)
            listeners.remove(publish)
            if not listeners:
                del observer.by_task[task_id]
            if not observer.by_task and host.plan_committed is observer:
                host.plan_committed = observer.previous
            release()


def _current_claim(host, task, binding, origin, claim, grants):
    """Replay only the ranges of a task-scoped Workbench proof, never its authority."""
    import hashlib
    import json

    from . import source_claim
    from .actor_source_tools import _recheck_ranges
    from .node_check import capsule_folder
    from .node_worker import actor_catalog
    from .parallel import node_worktree, settings
    from .source_workbench import Workbench

    ref = claim['ref']
    if not source_claim.HEX.fullmatch(ref):
        raise ValueError('Missing source proof')
    data = source_claim._read(host.home / 'source-claims' / ref, source_claim.MAX_PROOF_BYTES)
    proof = json.loads(data)
    if hashlib.sha256(data).hexdigest() != ref or proof['consumer']['task_id'] != origin:
        raise ValueError('Source proof no longer addresses the original task')
    ranges = [{k: row[k] for k in source_claim.RANGE_FIELDS} for row in proof['result']['ranges']]
    task_id, node_id = task['task_id'], binding['node_id']
    base = task['source']['pre_integration_commit']
    checkout = None
    cap, _, worktrees = settings(task)
    if cap > 1 and worktrees:
        owned = host.home / 'agent-workspace' / task['source']['subpath']
        checkout, failure = node_worktree(host, task_id, node_id, owned, base)
        if failure:
            raise ValueError('Source checkout unavailable')
    workbench = Workbench(host, task_id, bound_node=node_id, checkout=checkout)
    catalog = actor_catalog([capsule_folder(source_claim.CC).parent], host.home / 'ccstore',
                            grants, workbench.actor_workspace, host.home, task_id, node_id)
    # Give this catalog's child processes exactly their own actor context. No
    # process-wide environment mutation when several batches are in flight.
    environment = catalog.host.native_environment
    catalog.host.native_environment = lambda cc, cap: dict(
        environment(cc, cap), FACTORY_HOME=str(host.home), FACTORY_TASK_ID=task_id,
        FACTORY_AGENT_ROLE='actor', FACTORY_NODE_ID=node_id, FACTORY_ACTOR_DISPATCH_DIGEST=binding['digest'],
        FACTORY_WORKSPACE=str(workbench.actor_workspace), FACTORY_READ_TASKS='')
    release = binding['releases'][source_claim.CC]['release']
    return _recheck_ranges(catalog.host, release, binding['digest'], base, ranges, workbench=workbench)['workbench']


def _cached_map_candidate(host, task_id, node, scope):
    from . import reuse, scheduler

    task = host.get_task(task_id)
    binding = scheduler.bind_dispatch(host, task_id, node)
    key = _inspect_key(task, binding)
    if key not in scope['producers']:
        return None
    decision = reuse.lookup_reusable(host, key, 'inspect', exclude_task_id=task_id,
                                     readable_task_ids={scope['producers'][key]})
    if decision['action'] != 'reuse_receipt':
        return None
    record = decision['record']
    origin = record['task_id']
    # A previously accepted node may have been reopened since publication.
    original = _accepted_map(host, origin)
    if not original or original[0] != key or original[1]['node_verdict'] != record['record_id']:
        return None
    # Resolve portable inputs before exposing any records to the receiving task.
    rows = original[2]
    for row in rows:
        if row['obs_id'] == 'gui-cuda-op-profile':
            if host.read(task_id, row['obs_id'])['values'] != row['values']:
                return None
        elif 'workbench' in row['values']:
            claim = row['values']['workbench']
            row['values']['workbench'] = _current_claim(host, task, binding, origin, claim, scope['grants'])
    evidence = []
    for row in rows:
        if row['obs_id'] == 'gui-cuda-op-profile':
            evidence.append(row['obs_id'])
            continue
        artifacts = []
        for ref in row['source_artifacts']:
            artifact = host.read_artifact(origin, ref)
            artifacts.append(host.put_artifact(task_id, None, host.artifact_bytes(origin, ref),
                                               artifact['media_type'], None)['artifact_id'])
        local = host.append_observation(task_id, dict(
            kind=row['kind'], values=row['values'], source_artifacts=artifacts,
            limitations=row['limitations'], confidence=row['confidence'],
            host_run=dict(by='scheduler-reuse', node_id=node['node_id'], dispatch_digest=binding['digest'],
                          lineage=record['lineage'], source_observation=row['obs_id'])))
        evidence.append(local['obs_id'])
    return record, dict(engine_map=dict(refs=dict(evidence_ids=evidence)))


def _try_wave_map(host, task_id, node, scope):
    from .node_check import NodeChecks, _decision_state, _is_deterministic_only

    spec = node.get('check') or {}
    if (scope['task_id'] != task_id or scope['home'] != host.home or not scope['producers']
            or node['node_id'] != 'inspect_engine' or not node.get('final_contract')
            or node.get('checks_after') or node['depends_on'] or not spec.get('ccs')
            or [(o['name'], o['kind']) for o in spec['outputs']] != [('engine_map', 'evidence')]):
        return None
    parts, verdict, running = _decision_state(host, task_id, node)
    if running or verdict or any(not p['passed'] for p in parts.values()):
        return None
    if 'candidate' not in scope:
        if parts:
            return None
        scope['candidate'] = _cached_map_candidate(host, task_id, node, scope)
        scope['final'] = node['final_contract']
    if not scope['candidate'] or scope['final'] != node['final_contract']:
        return None

    # Reuse data, never another task's judgment. Submit only the already
    # contracted checks. The scheduler waits on pending_decisions as usual.
    record, candidates = scope['candidate']
    selector = 'node'
    if not _is_deterministic_only(spec):
        selector = next(('cc:' + cc['cc'] for cc in spec['ccs'] if cc['cc'] not in parts), 'node')
    if selector in scope['submitted']:
        return None
    scope['submitted'].add(selector)
    NodeChecks(host).start(task_id, node['node_id'], selector, candidates=candidates,
                           step_claim='Reuse the accepted engine map for this pinned source revision.')
    scope['hit']()
    return dict(mode='direct_reuse_inspect', node_id=node['node_id'], reused_from=record,
                evidence_id=candidates['engine_map']['refs']['evidence_ids'][0])


def try_direct_reuse_inspect(host, task_id, node):
    """SC-07: Offer a compatible inspection to the current task without an actor turn."""
    if node.get('kind') != 'inspect' or node.get('state') not in {'proposed', 'ready', 'running'}:
        return None
    from .scheduler import check_cross_run_reuse
    from .taskgraph import plan_get, _apply_patch

    scope = _wave_inspect.get()
    if scope is not None:
        try:
            if result := _try_wave_map(host, task_id, node, scope):
                return result
        except Exception:
            # A stale or unavailable candidate is a cache miss. Leave the
            # ordinary scheduler, actor and existing check policy in control.
            scope['candidate'] = None
            scope['submitted'].clear()
    decision = check_cross_run_reuse(host, task_id, node['node_id'])
    if decision['action'] != 'reuse_receipt':
        return None
    compat_key = decision['compat_key']
    obs_id = f'reuse:{node["node_id"]}:{compat_key[:16]}'
    graph = plan_get(host, task_id)
    try:
        with host._transaction():
            _apply_patch(host, task_id, {'complete': [dict(node_id=node['node_id'], evidence_ids=[obs_id])]},
                         graph['rev'], 0, scheduler=True)
        return dict(mode='direct_reuse_inspect', node_id=node['node_id'], evidence_id=obs_id,
                    reused_from=decision['record'])
    except Exception:
        return None


def _deliver_compiled(host, task, node, attempts, manager):
    """Seal and transfer the one retained compiled candidate for this delivery node."""
    from . import lab_compiled_delivery, scheduler
    from .lab_manager import LabManager
    from .store import FactoryError

    if len(attempts) != 1:
        return None  # The actor must identify which retained build this arm uses.
    task_id, node_id = task['task_id'], node['node_id']
    lm = manager or LabManager(host)
    try:
        contract, _ = lm._contract(task, task.get('contract_id'))
        lab_task = lab_compiled_delivery.pinned_task(contract, arm_id=node.get('arm'))
        scheduler.bind_dispatch(host, task_id, node)
        composed = lm.compose(task_id, lab_task, node_id=node_id, actor_node=node_id)
        sent = lm.send(task_id, composed['package_id'], f'compiled:{node_id}:{composed["package_id"]}',
                       actor_node=node_id)
    except (FactoryError, OSError, ValueError) as exc:
        # The actor can recover the handoff without substituting a source bundle.
        from . import telemetry
        telemetry.emit(host.home, 'lab.compiled_delivery_blocked', task_id, node_id=node_id,
                       reason=str(exc))
        return None
    if not sent.get('evidence_id'):
        return None
    return dict(mode='direct_compiled_deliver', node_id=node_id, request_id=sent['request_id'],
                package_id=composed['package_id'], evidence_id=sent['evidence_id'])


def try_direct_source_deliver(host, task_id, node, *, manager=None):
    """SC-01 / LM-01: Execute a pure source-only custody delivery directly in host Python (0 LLM turns).

    Requires:
    - node['kind'] == 'deliver'
    - task is in custody delivery mode (or delivery node does not require a Lab report wait)
    - upstream diff node already produced a verified (checkout, base_commit, head_tree) receipt
    - no Lab request already recorded for this node's delivery key
    Returns the durable custody receipt dict on success, or None to fall back to an actor turn.
    """
    if node.get('kind') != 'deliver' or node.get('state') not in {'proposed', 'ready', 'running'}:
        return None
    task = host.get_task(task_id)
    from . import scheduler as _sched
    from .lab_manager import LabManager, custody_delivery, custody_receipt
    if not custody_delivery(task, node):
        return None
    if custody_receipt(host, task, node):
        return None  # Already delivered; complete_verified_node will close it.
    from .lab_compiled_delivery import predecessor_attempts
    if predecessor_attempts(host, task_id, node['node_id']):
        return None
    from .parallel import settings
    max_nodes, _, worktrees = settings(task)
    cumulative = max_nodes > 1 and worktrees
    receipt = None
    stage = 'verify_source'
    try:
        receipt = (_materialized_delivery_source(host, task, node) if cumulative
                   else _upstream_diff_receipt(host, task_id, node))
        if (not receipt or not receipt.get('checkout') or not receipt.get('base_commit')
                or not receipt.get('head_tree') or not Path(receipt['checkout']).is_dir()):
            return None
        stage = 'load_contract'
        from . import contract_v2 as _cv2
        lm = manager or LabManager(host)
        loaded_contract = lm._contract(task, task['contract_id'])[0] if task.get('contract_id') else None
        cand_arms = _cv2.arms_for(loaded_contract, ['candidate']) if isinstance(loaded_contract, dict) else []
        if not cand_arms and isinstance(loaded_contract, dict):
            cand_arms = _cv2.arms_for(loaded_contract, ['combined'])
        if not cand_arms:
            return None
        preferred_arm = node.get('arm') if isinstance(node.get('arm'), str) else None
        if preferred_arm in cand_arms:
            cand_arm = preferred_arm
        elif len(cand_arms) == 1:
            cand_arm = cand_arms[0]
        else:
            norm_node = node['node_id'].lower().replace('_', '-')
            matched = [a for a in cand_arms if a.lower() in norm_node
                       or (a.lower().startswith('candidate-') and norm_node.endswith('-' + a.lower()[len('candidate-'):]))]
            if len(matched) == 1:
                cand_arm = matched[0]
            else:
                from . import taskgraph as _tg
                deliver_nodes = [n['node_id'] for n in _tg.plan_get(host, task_id)['nodes'] if n.get('kind') == 'deliver']
                if node['node_id'] in deliver_nodes and len(deliver_nodes) == len(cand_arms):
                    cand_arm = cand_arms[deliver_nodes.index(node['node_id'])]
                else:
                    return None
        baseline_arms = _cv2.arms_for(loaded_contract, ['baseline', 'reference']) if isinstance(loaded_contract, dict) else []

        checks = (loaded_contract.get('correctness') or {}).get('checks', [])
        required_baselines = {arm for check in checks
                              for arm in _cv2.arms_for(loaded_contract, check.get('applies_to', []))
                              if arm in baseline_arms}
        baseline_subject = (task.get('source') or {}).get('baseline_subject')
        shared_stock = bool((task.get('constraints') or {}).get('shared_stock_policy'))
        if required_baselines and not shared_stock and (len(required_baselines) != 1 or not isinstance(baseline_subject, dict)):
            return None
        engine = ((loaded_contract.get('subject') or {}).get('engine') or {}).get('name')
        profile = (loaded_contract.get('target') or {}).get('profile')
        recipe = 'llama-server-cuda-sm121' if (engine, profile) == ('llama.cpp', 'spark-gb10') else 'source-only'
        stage = 'seal_source'
        bundle = lm.source_bundle(
            task_id,
            checkout=receipt['checkout'],
            base=receipt['base_commit'],
            recipe=recipe,
            receipt=receipt,
            include_base=True,
            worktree=not cumulative and (Path(receipt['checkout']) / '.git').is_file(),
        )
        subjects = {'candidate': bundle['subject']}
        arm_subjects = {cand_arm: 'candidate'}
        if required_baselines and not shared_stock:
            reference_identity = baseline_subject.get('identity') or {}
            candidate_identity = bundle['subject']['identity']
            if (reference_identity == candidate_identity or any(
                    reference_identity.get(key) == candidate_identity[key]
                    for key in ('head_tree', 'artifact_id') if key in candidate_identity)):
                return None
            subjects['baseline'] = baseline_subject
            arm_subjects[next(iter(required_baselines))] = 'baseline'
        stage = 'draft_lab_task'
        draft = lm.draft_task(
            task_id,
            arm_subjects,
            subjects,
            purpose=node.get('objective') or node.get('title') or 'source delivery',
        )
        if not isinstance(draft, dict) or draft.get('problems') or not draft.get('lab_task'):
            raise ValueError(f"Lab task draft rejected: {draft.get('problems') if isinstance(draft, dict) else None}")
        stage = 'compose_package'
        composed = lm.compose(task_id, draft['lab_task'], node_id=node['node_id'])
        stage = 'bind_dispatch'
        _sched.bind_dispatch(host, task_id, node)
        idem_key = f'{task_id}:{node["node_id"]}:{receipt["head_tree"]}'
        stage = 'send_package'
        sent = lm.send(
            task_id,
            composed['package_id'],
            idem_key,
            wait_for_report=False,
            actor_node=node['node_id'],
        )
        return dict(mode='direct_source_deliver', node_id=node['node_id'],
                    request_id=sent['request_id'], package_id=composed['package_id'],
                    bundle_artifact_id=bundle['artifact_id'])
    except Exception as exc:
        from .redact import sanitize

        _sched.host_record(host, task_id, 'direct_delivery_failure', dict(
            node_id=node['node_id'], final_contract=node.get('final_contract'),
            generation=node.get('checks_after'), stage=stage, error_type=type(exc).__name__,
            diagnostic=sanitize(str(exc))[:1000], head_tree=(receipt or {}).get('head_tree')),
            by='controller', module=__name__,
            limitations='Direct delivery failed. Recovery may use the normal dispatch path.')
        return None


def _extract_sealed_patch(checkout: Path, base_commit: str) -> tuple[bytes, str, tuple[str, ...]]:
    """Extract a sealed git format-patch and exact touched repo-relative paths from a lane worktree."""
    import hashlib
    import subprocess

    changed_raw = subprocess.check_output(
        ['git', 'diff', '--name-only', f'{base_commit}..HEAD'],
        cwd=checkout, text=True,
    )
    paths = tuple(sorted(p.strip() for p in changed_raw.splitlines() if p.strip()))
    if not paths:
        return b'', '', ()
    with tempfile.TemporaryDirectory(prefix='cdr-patch-') as td:
        subprocess.run(
            ['git', 'format-patch', '--stdout', f'{base_commit}..HEAD'],
            cwd=checkout, check=True, stdout=open(Path(td) / 'lane.patch', 'wb'),
        )
        raw = (Path(td) / 'lane.patch').read_bytes()
    return raw, hashlib.sha256(raw).hexdigest(), paths


def try_direct_combine_cdr(
    host,
    task_id: str,
    node: dict,
    *,
    wave_dir: str | Path | None = None,
    base_repo: str | Path | None = None,
    base_ref: str | None = None,
    data_slot: object | None = None,
    runtime_slot: object | None = None,
    deliveries_budget: int | None = None,
    target_profile: str | None = None,
    tactics_ledger: list | None = None,
    predictor=None,
) -> dict | None:
    """Host-direct 0-LLM execution for the terminal ``combine_cdr`` (``kind: merge``) DAG node.

    Uses the official ``scheduler.select_cdr_wave`` (Actor + Checker) and ``cdr_pipeline`` to:
      1. Collect sealed patches from healthy upstream ``integrate_*`` lanes (fault-isolating any
         failed/empty lane so it never stalls the wave).
      2. Run the 3-stage pre-compile filter (Traits -> Tactics Ledger/VRAM -> Roofline/RSI Top-K)
         and verify with ``scheduler.select_cdr_wave.verify``.
      3. Compose each unique C-patch source tree ONCE (compile-once dedup via ``compose_unique_sources``).
      4. Persist ``cdr-filter-report.json``, ``predicted-heatmap.json``, and ``cdr-composed-manifest.json``.
    """
    import json
    from . import cdr_pipeline, variant_matrix
    from .ccs.cdr_wave_selector import run as selector_cc
    from .rsi_predictor_bridge import DefaultRooflinePredictor
    from .variant_matrix import SlotOption, SlotSpec

    task = host.get_task(task_id) if host is not None else {}
    out_dir = Path(wave_dir) if wave_dir is not None else (Path(host.home) / 'cdr-waves' / task_id)
    out_dir.mkdir(parents=True, exist_ok=True)
    target = str(target_profile or (task.get('target') if isinstance(task, dict) else None) or 'bluezone-sm89')
    budget = int(deliveries_budget or ((task.get('constraints') or {}).get('deliveries_per_run') if isinstance(task, dict) else None) or 16)

    # 1. Fault-isolated patch collection across upstream integrate_* lanes
    deps = list(node.get('depends_on') or ())
    c_slots: list[SlotSpec] = []
    skipped_lanes: list[dict] = []
    seen_owned: set[str] = set()
    resolved_repo: Path | None = Path(base_repo) if base_repo else None
    resolved_base: str | None = base_ref

    for dep_id in deps:
        receipt = _upstream_diff_receipt(host, task_id, {'node_id': dep_id, 'depends_on': [dep_id]})
        if not receipt or not receipt.get('checkout') or not receipt.get('base_commit'):
            skipped_lanes.append({'node_id': dep_id, 'reason': 'no_verified_diff_receipt'})
            continue
        checkout = Path(receipt['checkout'])
        base = str(receipt['base_commit'])
        if not checkout.is_dir():
            skipped_lanes.append({'node_id': dep_id, 'reason': 'checkout_missing'})
            continue
        try:
            raw_patch, sha, touched = _extract_sealed_patch(checkout, base)
        except Exception as exc:
            skipped_lanes.append({'node_id': dep_id, 'reason': f'patch_extract_failed: {exc}'})
            continue
        if not raw_patch or not touched:
            skipped_lanes.append({'node_id': dep_id, 'reason': 'empty_patch'})
            continue
        overlap = seen_owned & set(touched)
        if overlap:
            skipped_lanes.append({'node_id': dep_id, 'reason': f'overlapping_paths: {sorted(overlap)}'})
            continue
        seen_owned.update(touched)
        if resolved_repo is None:
            resolved_repo = checkout
        if resolved_base is None:
            resolved_base = base
        c_slots.append(SlotSpec(
            name=f'C_{dep_id}',
            dimension='C',
            owned_paths=touched,
            options=(
                SlotOption(name='stock'),
                SlotOption(name=dep_id, patch=raw_patch, patch_sha256=sha, cdr_traits=(f'patch:{dep_id}',)),
            ),
        ))

    if not c_slots:
        c_slots.append(SlotSpec(name='C_base', dimension='C', owned_paths=(), options=(SlotOption(name='stock'),)))

    d_slot = data_slot if isinstance(data_slot, SlotSpec) else SlotSpec(
        name='D_data', dimension='D', owned_paths=(), options=(SlotOption(name='stock'),),
    )
    r_slot = runtime_slot if isinstance(runtime_slot, SlotSpec) else SlotSpec(
        name='R_runtime',
        dimension='R',
        owned_paths=(),
        options=(
            SlotOption(name='stock'),
            SlotOption(name='cuda_graph', env_flags={'GGML_CUDA_GRAPH_OPT': '1'}, cdr_traits=('cuda_graph',)),
            SlotOption(name='flash_attn', launch_flags={'-fa': 'on'}, cdr_traits=('flash_attn',)),
            SlotOption(
                name='graph_fa_ub512',
                launch_flags={'-fa': 'on', '-ub': '512'},
                env_flags={'GGML_CUDA_GRAPH_OPT': '1'},
                cdr_traits=('cuda_graph', 'flash_attn'),
            ),
        ),
    )
    all_slots = [*c_slots, d_slot, r_slot]

    # 2. Actor + Checker via cdr_pipeline + official scheduler.select_cdr_wave.verify
    wave_id = out_dir.name
    if predictor is None:
        roofline = DefaultRooflinePredictor()
        predictor = lambda c: roofline.score(c, target_profile=target).predicted_tok_s

    selected, report, heatmap = cdr_pipeline.run_cdr_selection(
        all_slots,
        wave_id=wave_id,
        target_profile=target,
        deliveries_budget=budget,
        tactics_ledger=tactics_ledger,
        predictor=predictor,
    )
    verify_res = selector_cc.verify({
        'selected': [{'choices': dict(c.choices)} for c in selected],
        'max_combos': budget,
    })
    if not verify_res.get('done'):
        raise ValueError(f"scheduler.select_cdr_wave.verify failed: {verify_res.get('checks')}")

    # 3. Compile-once source composition
    composed_manifest: dict = {'unique_count': 0, 'total_combos': len(selected), 'sources': {}}
    if resolved_repo is not None and resolved_base is not None:
        comp = cdr_pipeline.compose_unique_sources(resolved_repo, resolved_base, selected, out_dir / 'composed-worktrees')
        composed_manifest['unique_count'] = comp['unique_count']
        for skey, res in comp['unique_sources'].items():
            composed_manifest['sources'][skey] = {
                'ok': res.ok,
                'worktree_dir': str(res.worktree_dir),
                'tree': res.tree,
                'commit': res.commit,
                'variant_id': res.variant_id,
                'conflict_receipt': res.conflict_receipt,
            }

    report['skipped_lanes'] = skipped_lanes
    report_path, heatmap_path = cdr_pipeline.write_cdr_artifacts(out_dir, report, heatmap)
    manifest_path = out_dir / 'cdr-composed-manifest.json'
    manifest_path.write_text(json.dumps(composed_manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    result = {
        'mode': 'direct_combine_cdr',
        'node_id': node.get('node_id', 'combine_cdr'),
        'wave_id': wave_id,
        'selected_count': len(selected),
        'unique_builds': composed_manifest['unique_count'] or report['funnel']['unique_source_builds'],
        'patch_count': sum(1 for s in all_slots for o in s.options if o.patch),
        'raw_total': report['funnel']['raw_total'],
        'skipped_lanes': skipped_lanes,
        'checks': verify_res.get('checks') or [],
        'report_path': str(report_path),
        'heatmap_path': str(heatmap_path),
        'manifest_path': str(manifest_path),
    }
    if host is not None and hasattr(host, 'put_artifact'):
        host.put_artifact(
            task_id, f"cdr-combine:{result['node_id']}",
            json.dumps(result, sort_keys=True).encode('utf-8'),
            'application/json', None,
        )
    return result


def execute_direct_node(host, task_id, node, *, manager=None):
    """Run an eligible node through the host, preserving its contracted reviews."""
    if node.get('kind') == 'inspect':
        return try_direct_reuse_inspect(host, task_id, node)
    if node.get('kind') == 'merge' and (
        node.get('node_id') == 'combine_cdr'
        or 'scheduler.select_cdr_wave' in (node.get('capsules') or ())
    ):
        return try_direct_combine_cdr(host, task_id, node)
    if node.get('kind') == 'deliver':
        from .lab_compiled_delivery import predecessor_attempts
        from .lab_manager import custody_delivery, custody_receipt

        attempts = predecessor_attempts(host, task_id, node['node_id'])
        if not attempts:
            return try_direct_source_deliver(host, task_id, node, manager=manager)
        task = host.get_task(task_id)
        if (node.get('state') in {'proposed', 'ready', 'running'}
                and custody_delivery(task, node) and not custody_receipt(host, task, node)):
            return _deliver_compiled(host, task, node, attempts, manager)
    return None


def build_agent_context(host, task, node, final=None):
    """Build compact, high-signal context for coding/research agents (better utilization, less waste).

    Surfaces:
    - callable_tools: actor-callable tools on bound CCs (e.g. locate_hooks, local_patch_check, verify_change)
    - prior_lessons: recent cross-run lab outcomes & stable failures so agents never repeat dead ends
    - branch_role: explicit hypothesis/differentiation for multi-delivery concurrent branches
    """
    from .controller import read_tasks
    from .redact import sanitize
    from .scheduler import catalog
    from .tactics_ledger import list_tactics
    known = catalog(store=host, task_id=task.get('task_id'))
    callable_tools = {}
    for entry in (final or {}).get('ccs') or ():
        cc_id = entry.get('cc')
        info = known.get(cc_id) or {}
        roles = info.get('capability_roles') or {}
        actor_caps = sorted(cap for cap, aud in roles.items() if aud in {'actor', 'both'})
        if actor_caps:
            callable_tools[cc_id] = actor_caps

    cur_tid = task.get('task_id')
    try:
        allowed_tasks = set(read_tasks(task))
    except ValueError:
        allowed_tasks = set()
    if cur_tid:
        allowed_tasks.add(cur_tid)
    if hasattr(host, 'readable'):
        scoped_allowed = set(host.readable)
        if getattr(host, 'task_id', None):
            scoped_allowed.add(host.task_id)
        allowed_tasks &= scoped_allowed
    ordered_allowed = sorted(allowed_tasks)

    prior_lessons = []
    try:
        db = getattr(host, '_store', host)._db
        rows = []
        if ordered_allowed:
            placeholders = ','.join('?' for _ in ordered_allowed)
            rows = db.execute(
                f'SELECT kind, task_id, node_id, state, metadata FROM reuse_index '
                f'WHERE task_id IN ({placeholders}) AND state IN (?, ?) ORDER BY created DESC LIMIT 8',
                (*ordered_allowed, 'succeeded', 'stable_failure'),
            ).fetchall()
        import json
        for row in rows:
            meta = json.loads(row['metadata']) if row['metadata'] else {}
            prior_lessons.append(dict(
                kind=row['kind'], task_id=row['task_id'], node_id=row['node_id'],
                state=row['state'],
                reason=meta.get('reason') or meta.get('summary') or meta.get('cause') or meta.get('error'),
                owner=meta.get('owner'),
            ))
    except Exception:
        pass

    from .node_contract import node_review
    context = dict(
        callable_tools=callable_tools,
        prior_lessons=prior_lessons[:5],
        tactics_lessons=[
            dict(tactic_id=row.get('tactic_id'), outcome=row.get('outcome'),
                 lesson=sanitize(str(row.get('lesson') or row.get('hypothesis') or ''))[:500],
                 obs_id=row.get('obs_id'))
            for row in list_tactics(host, task_ids=ordered_allowed, limit=5)
        ],
        branch=(node['branch'].get('hypothesis') if isinstance(node.get('branch'), dict) else node.get('branch')),
        branch_id=node.get('node_id'),
        branch_objective=node.get('objective') or node.get('title'),
        deterministic_verify=bool(final and not node_review(final)),
    )

    if node.get('kind') == 'deliver' and task.get('task_id'):
        from .scheduler import _host_records

        for obs_id, failure, _ in reversed(_host_records(host, task['task_id'], 'direct_delivery_failure')):
            if (failure['node_id'], failure['final_contract'], failure['generation']) == (
                    node.get('node_id'), node.get('final_contract'), node.get('checks_after')):
                context['direct_delivery_failure'] = dict(failure, obs_id=obs_id)
                break
    return context
