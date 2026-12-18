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


def _upstream_cdr_handoff(host, task_id, node):
    """Load the latest closed upstream ``combine_cdr`` handoff (composed variants + arm_runtimes)."""
    import json
    from .taskgraph import plan_get

    if host is None or not hasattr(host, '_db'):
        return None
    deps = set(node.get('depends_on') or node.get('predecessors') or ())
    if not deps:
        return None
    try:
        graph = plan_get(host, task_id)
    except Exception:
        return None
    done_deps = {n['node_id'] for n in graph['nodes'] if n['node_id'] in deps and n['state'] == 'done'}
    if not done_deps:
        return None
    rows = host._db.execute(
        'SELECT obs_id, "values" FROM observations WHERE task_id=? AND kind=? ORDER BY rowid DESC',
        (task_id, 'cdr_combine'),
    ).fetchall()
    for obs_id, raw in rows:
        try:
            values = json.loads(raw)
        except ValueError:
            continue
        if isinstance(values, dict) and values.get('node_id') in done_deps:
            return dict(values, obs_id=obs_id)
    return None


def _select_cdr_variant_for_deliver(handoff: dict, cand_arm: str, node: dict) -> dict | None:
    """Pick the best composed variant from a ``combine_cdr`` handoff for a delivery arm."""
    variants = [v for v in (handoff.get('variants') or ()) if isinstance(v, dict)]
    if not variants and isinstance(handoff.get('primary_variant'), dict):
        variants = [handoff['primary_variant']]
    if not variants:
        return None
    for v in variants:
        if v.get('arm') == cand_arm or v.get('combo_id') == cand_arm:
            return v
    primary = handoff.get('primary_variant')
    if isinstance(primary, dict) and primary.get('ok') and primary.get('worktree_dir'):
        return primary
    for v in variants:
        if v.get('ok') and v.get('worktree_dir') and v.get('has_diff'):
            return v
    for v in variants:
        if v.get('ok') and v.get('worktree_dir'):
            return v
    return None


def _build_arm_runtime_spec(variant: dict, *, wave_id: str | None = None, variant_count: int = 1,
                            allowed_env_keys=None) -> dict | None:
    """Project a composed CDR variant's env/args/activation_markers into a valid lab_task arm_runtime."""
    from . import bluezone_screen

    raw_env = dict(variant.get('env') or {})
    raw_args = list(variant.get('args') or ())
    raw_markers = list(variant.get('activation_markers') or ())
    spec: dict = {}
    if raw_env:
        spec['env'] = bluezone_screen.validate_runtime_env(raw_env, allowed_env_keys=allowed_env_keys)
    if raw_args:
        decoded = bluezone_screen.arm_runtime({'args': raw_args}, allowed_env_keys=allowed_env_keys)
        launch_args, _ = bluezone_screen.launch(decoded, allowed_env_keys=allowed_env_keys)
        if launch_args:
            spec['args'] = launch_args
    if raw_markers:
        spec['activation_markers'] = bluezone_screen.validate_activation_markers(raw_markers)
    choices = variant.get('choices') or {}
    if wave_id or choices:
        choice_str = ', '.join(f'{k}={v}' for k, v in sorted(choices.items()))
        note = f'cdr_wave={wave_id or "wave"} variants={variant_count} combo={variant.get("combo_id") or "primary"}'
        if choice_str:
            note = f'{note} ({choice_str})'
        spec['notes'] = note[:500]
    return spec or None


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
        cdr_handoff = _upstream_cdr_handoff(host, task_id, node)
        if cdr_handoff is None:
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
        compact_cdr_multi_arm = False
        cand_arm: str | None = None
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
                elif (cdr_handoff is not None
                      and len(deliver_nodes) == 1
                      and node['node_id'] == deliver_nodes[0]):
                    # Compact single deliver_wave sink downstream of combine_cdr carrying multiple contract arms.
                    compact_cdr_multi_arm = True
                else:
                    return None

        stage = 'verify_source'
        arm_runtimes = None
        allowed_env_keys = None
        selected_variant = None
        multi_arm_pairs: list[tuple[str, dict, dict]] = []
        if compact_cdr_multi_arm and cdr_handoff is not None:
            raw_allowed = cdr_handoff.get('allowed_env_keys') or ()
            allowed_env_keys = set(raw_allowed) if raw_allowed else None
            raw_variants = [v for v in (cdr_handoff.get('variants') or ()) if isinstance(v, dict)]
            if not raw_variants and isinstance(cdr_handoff.get('primary_variant'), dict):
                raw_variants = [cdr_handoff['primary_variant']]
            valid_variants = [
                v for v in raw_variants
                if v.get('ok') and v.get('worktree_dir') and v.get('base_commit') and v.get('tree')
                and Path(v['worktree_dir']).is_dir()
            ]
            if not valid_variants:
                return None
            # Map each contract candidate arm to its corresponding composed CDR variant (capped by available variants).
            for arm_id, variant in zip(cand_arms, valid_variants):
                v_receipt = {
                    'checkout': variant.get('worktree_dir'),
                    'base_commit': variant.get('base_commit'),
                    'head_tree': variant.get('tree'),
                    'diff_sha256': variant.get('diff_sha256'),
                }
                multi_arm_pairs.append((arm_id, variant, v_receipt))
            if not multi_arm_pairs:
                return None
            receipt = multi_arm_pairs[0][2]
        else:
            assert cand_arm is not None
            if cdr_handoff is not None:
                selected_variant = _select_cdr_variant_for_deliver(cdr_handoff, cand_arm, node)
                if selected_variant is not None:
                    receipt = {
                        'checkout': selected_variant.get('worktree_dir'),
                        'base_commit': selected_variant.get('base_commit'),
                        'head_tree': selected_variant.get('tree'),
                        'diff_sha256': selected_variant.get('diff_sha256'),
                    }
                    raw_allowed = cdr_handoff.get('allowed_env_keys') or ()
                    allowed_env_keys = set(raw_allowed) if raw_allowed else None
                    rt_spec = _build_arm_runtime_spec(
                        selected_variant,
                        wave_id=cdr_handoff.get('wave_id'),
                        variant_count=len(cdr_handoff.get('variants') or ()),
                        allowed_env_keys=allowed_env_keys,
                    )
                    if rt_spec:
                        arm_runtimes = {cand_arm: rt_spec}
            if receipt is None:
                receipt = (_materialized_delivery_source(host, task, node) if cumulative
                           else _upstream_diff_receipt(host, task_id, node))
            if (not receipt or not receipt.get('checkout') or not receipt.get('base_commit')
                    or not receipt.get('head_tree') or not Path(receipt['checkout']).is_dir()):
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
        bundle_artifact_ids: list[str] = []
        if compact_cdr_multi_arm:
            # Compile-once source bundle deduplication across all CDR arms sharing the same (base_commit, head_tree).
            subjects: dict[str, dict] = {}
            arm_subjects: dict[str, str] = {}
            arm_runtimes = {}
            tree_to_subject_key: dict[tuple[str, str], str] = {}
            for arm_id, variant, v_receipt in multi_arm_pairs:
                tree_key = (str(v_receipt['base_commit']), str(v_receipt['head_tree']))
                subj_key = tree_to_subject_key.get(tree_key)
                if subj_key is None:
                    b = lm.source_bundle(
                        task_id,
                        checkout=v_receipt['checkout'],
                        base=v_receipt['base_commit'],
                        recipe=recipe,
                        receipt=v_receipt,
                        include_base=True,
                        worktree=False,
                    )
                    subj_key = f'cdr-src-{len(tree_to_subject_key)}'
                    tree_to_subject_key[tree_key] = subj_key
                    subjects[subj_key] = b['subject']
                    bundle_artifact_ids.append(b['artifact_id'])
                arm_subjects[arm_id] = subj_key
                rt_spec = _build_arm_runtime_spec(
                    variant,
                    wave_id=cdr_handoff.get('wave_id') if cdr_handoff else None,
                    variant_count=len(multi_arm_pairs),
                    allowed_env_keys=allowed_env_keys,
                )
                if rt_spec:
                    arm_runtimes[arm_id] = rt_spec
            if not arm_runtimes:
                arm_runtimes = None
            bundle = {'artifact_id': bundle_artifact_ids[0], 'subject': subjects[arm_subjects[multi_arm_pairs[0][0]]]}
        else:
            use_worktree = (
                cdr_handoff is None
                and not cumulative
                and (Path(receipt['checkout']) / '.git').is_file()
            )
            bundle = lm.source_bundle(
                task_id,
                checkout=receipt['checkout'],
                base=receipt['base_commit'],
                recipe=recipe,
                receipt=receipt,
                include_base=True,
                worktree=use_worktree,
            )
            bundle_artifact_ids = [bundle['artifact_id']]
            subjects = {'candidate': bundle['subject']}
            arm_subjects = {cand_arm: 'candidate'}
        if required_baselines and not shared_stock:
            reference_identity = baseline_subject.get('identity') or {}
            for subj_val in subjects.values():
                candidate_identity = subj_val.get('identity') or {}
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
            arm_runtimes=arm_runtimes,
            allowed_env_keys=allowed_env_keys,
        )
        if not isinstance(draft, dict) or draft.get('problems') or not draft.get('lab_task'):
            raise ValueError(f"Lab task draft rejected: {draft.get('problems') if isinstance(draft, dict) else None}")
        stage = 'compose_package'
        composed = lm.compose(task_id, draft['lab_task'], node_id=node['node_id'])
        stage = 'bind_dispatch'
        _sched.bind_dispatch(host, task_id, node)
        if compact_cdr_multi_arm:
            import hashlib as _hashlib
            wave_digest = _hashlib.sha256(
                '|'.join(f'{a}:{r["head_tree"]}' for a, _, r in multi_arm_pairs).encode('utf-8')
            ).hexdigest()[:16]
            idem_key = f'{task_id}:{node["node_id"]}:{wave_digest}'
        else:
            idem_key = f'{task_id}:{node["node_id"]}:{receipt["head_tree"]}'
        stage = 'send_package'
        sent = lm.send(
            task_id,
            composed['package_id'],
            idem_key,
            wait_for_report=False,
            actor_node=node['node_id'],
        )
        out = dict(mode='direct_source_deliver', node_id=node['node_id'],
                   request_id=sent['request_id'], package_id=composed['package_id'],
                   bundle_artifact_id=bundle['artifact_id'])
        if cdr_handoff is not None:
            out.update(
                cdr_wave_id=cdr_handoff.get('wave_id'),
                cdr_manifest_path=cdr_handoff.get('manifest_path'),
                cdr_variant_count=len(multi_arm_pairs) if compact_cdr_multi_arm else len(cdr_handoff.get('variants') or ()),
                unique_source_bundles=len(bundle_artifact_ids),
                delivered_arms=[a for a in arm_subjects if a in cand_arms],
                arm_runtimes=arm_runtimes,
            )
        return out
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
    raw = subprocess.check_output(
        ['git', 'format-patch', '--stdout', f'{base_commit}..HEAD'],
        cwd=checkout,
    )
    return raw, hashlib.sha256(raw).hexdigest(), paths


def _resolve_node_contract(host, task_id: str, node: dict) -> dict | None:
    """Resolve the compiled node contract for ``node`` when backed by a Store task."""
    if host is None or not task_id or not hasattr(host, 'get_task'):
        return None
    try:
        from . import node_contract
        task = host.get_task(task_id)
        doc = node_contract.for_task(task)
    except Exception:
        return None
    if not isinstance(doc, dict):
        return None
    target_name = node.get('node_contract') or node.get('node_id')
    for entry in doc.get('nodes') or ():
        if isinstance(entry, dict) and entry.get('node_id') == target_name:
            return entry
    return None


def _combine_cdr_node_meta(host, task_id: str, node: dict) -> tuple[bool, set[str], dict | None]:
    """Return ``(is_merge_role, eligible_ccs, node_contract)`` for ``combine_cdr`` dispatch matching."""
    nc = _resolve_node_contract(host, task_id, node)
    node_facts = ((node.get('briefing') or {}).get('facts') or ()) if isinstance(node.get('briefing'), dict) else ()
    nc_facts = ((nc.get('briefing') or {}).get('facts') or ()) if isinstance(nc, dict) and isinstance(nc.get('briefing'), dict) else ()
    is_merge_role = bool(
        node.get('kind') == 'merge'
        or node.get('role') == 'merge'
        or 'role=merge' in node_facts
        or (isinstance(nc, dict) and (nc.get('role') == 'merge' or 'role=merge' in nc_facts))
    )
    # If the caller supplied an explicit node contract (work/capsules), treat it as authoritative
    # rather than re-injecting dropped capsules from a contract file on disk.
    explicit_contract = isinstance(node.get('work'), dict) or 'capsules' in node
    sources = (node,) if explicit_contract else (node, nc)
    eligible: set[str] = set()
    for src in sources:
        if not isinstance(src, dict):
            continue
        work = src.get('work') if isinstance(src.get('work'), dict) else {}
        for cc in work.get('eligible_ccs') or ():
            if isinstance(cc, str) and cc:
                eligible.add(cc)
        for cc in src.get('capsules') or ():
            if isinstance(cc, str) and cc:
                eligible.add(cc)
        for entry in src.get('ccs') or ():
            if isinstance(entry, dict) and isinstance(entry.get('cc'), str) and entry['cc']:
                eligible.add(entry['cc'])
        check = src.get('check') if isinstance(src.get('check'), dict) else {}
        for entry in check.get('ccs') or ():
            if isinstance(entry, dict) and isinstance(entry.get('cc'), str) and entry['cc']:
                eligible.add(entry['cc'])
        cap = src.get('capability') or work.get('capability')
        if isinstance(cap, str) and '.' in cap:
            eligible.add(cap.rpartition('.')[0])
    return is_merge_role, eligible, nc


def is_direct_combine_cdr_node(host, task_id: str, node: dict) -> bool:
    """True when ``node`` is a host-direct ``combine_cdr`` merge node (schema-compatible ``kind='integrate'`` or raw ``kind='merge'``)."""
    if not isinstance(node, dict):
        return False
    is_merge_role, eligible, _ = _combine_cdr_node_meta(host, task_id, node)
    return bool(is_merge_role and (node.get('node_id') == 'combine_cdr' or 'scheduler.select_cdr_wave' in eligible))


def _load_task_contract_and_input(host, task: dict) -> tuple[dict | None, dict | None]:
    """Load the task's ``factory.contract/2`` document and optional retained ``intent.contract/2`` TaskInput."""
    import json
    from . import contract as contract_mod, requirements as req

    loaded_contract = None
    task_input = None
    if host is not None and isinstance(task, dict) and task.get('contract_id'):
        try:
            loaded_contract = contract_mod.load_for_task(task, task['contract_id'])
        except Exception:
            try:
                raw = host.artifact_bytes(task['task_id'], f'contract:{task["contract_id"]}')
                loaded_contract = json.loads(raw)
            except Exception:
                loaded_contract = None
        try:
            handoff = contract_mod.planner_handoff_directory(task, host.home)
            if handoff is not None and (handoff / 'task_input.yaml').is_file():
                task_input = req.parse_text((handoff / 'task_input.yaml').read_text(encoding='utf-8'))
        except Exception:
            task_input = None
    if isinstance(loaded_contract, dict) and loaded_contract.get('schema') == 'intent.contract/2' and task_input is None:
        task_input = loaded_contract
    return loaded_contract, task_input


def _parse_declared_slot_options(raw_options, *, default_gate: str = 'bit_exact') -> list:
    """Convert contract/task-declared option dicts into validated ``SlotOption`` objects."""
    from .variant_matrix import SlotOption

    out = [SlotOption(name='stock')]
    seen = {'stock'}
    if not isinstance(raw_options, (list, tuple)):
        return out
    for idx, item in enumerate(raw_options):
        if isinstance(item, SlotOption):
            if item.name not in seen:
                seen.add(item.name)
                out.append(item)
            continue
        if not isinstance(item, dict):
            continue
        name = str(item.get('name') or f'opt_{idx + 1}').strip()
        if not name or name in seen:
            continue
        seen.add(name)
        env_flags = {str(k): str(v) for k, v in (item.get('env_flags') or item.get('env') or {}).items()}
        launch_flags = {
            str(k): (None if v is None else str(v))
            for k, v in (item.get('launch_flags') or item.get('flags') or {}).items()
        }
        out.append(SlotOption(
            name=name,
            env_flags=env_flags,
            launch_flags=launch_flags,
            prediction_inputs=dict(item.get('prediction_inputs') or {}),
            tactic_ids=tuple(str(t) for t in (item.get('tactic_ids') or ()) if t),
            cdr_traits=tuple(str(t) for t in (item.get('cdr_traits') or item.get('traits') or ()) if t),
            requires_traits=tuple(str(t) for t in (item.get('requires_traits') or ()) if t),
            conflicts_with_traits=tuple(str(t) for t in (item.get('conflicts_with_traits') or ()) if t),
            gate_policy=str(item.get('gate_policy') or default_gate),
        ))
    return out


def _catalog_packs_for_target(target: str, model_name: str | None = None) -> list[dict]:
    """Read target-compatible model packs dynamically from ``pack-catalog.json``."""
    import json
    from . import model_catalog

    cat_path = model_catalog.find_pack_catalog_path()
    if cat_path is None:
        return []
    try:
        doc = json.loads(cat_path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return []
    targets_map = doc.get('targets') if isinstance(doc, dict) else None
    if not isinstance(targets_map, dict):
        return []
    t_entry = targets_map.get(target)
    if not isinstance(t_entry, dict):
        return []
    raw_packs = t_entry.get('packs')
    if not isinstance(raw_packs, dict):
        return []
    packs = [p for p in raw_packs.values() if isinstance(p, dict) and p.get('pack_id')]
    if model_name:
        tokens = [tok for tok in model_name.lower().replace('_', '-').split('-') if len(tok) >= 3]
        if tokens:
            family = tokens[0]
            filtered = [
                p for p in packs
                if family in ' '.join([
                    str(p.get('pack_id') or ''),
                    str(p.get('label') or ''),
                    str(p.get('model_id') or ''),
                ]).lower()
            ]
            if filtered:
                return filtered
    return packs


_CDR_DATA_AXIS_PARTS = frozenset({
    'weight-pack-compiler', 'prefix-reuse', 'residency-policy', 'expert-cache',
    'positional-state-store', 'placement', 'kv-cache', 'quantization', 'memory-planning',
})


def _fixed_axes_from_contract_local(task_input) -> dict[str, int] | None:
    """Derive locked wave axes (such as D=1 when weights/KV stay fixed) without importing scheduler/transport."""
    from collections.abc import Mapping
    import re
    from . import requirements as req

    if not isinstance(task_input, Mapping):
        return None
    ec = task_input.get('execution_constraints') if isinstance(task_input.get('execution_constraints'), Mapping) else {}
    raw_fixed = ec.get('fixed_axes')
    fixed: dict[str, int] = {}
    if isinstance(raw_fixed, Mapping):
        for k, v in raw_fixed.items():
            if type(v) is int and v >= 1:
                fixed[str(k)] = v
    elif isinstance(raw_fixed, (list, tuple)):
        for k in raw_fixed:
            if isinstance(k, str) and k.strip():
                fixed[k.strip()] = 1
    if not any(k.lower() in {'d', 'data'} for k in fixed):
        pinfo = req.pack_info(task_input)
        changed_parts, _, _ = req.scope_parts(task_input)
        changed_names = {str(p.get('node_type') or '').strip().lower() for p in changed_parts}
        obj_text = req.objective_text(task_input).lower()
        allows_data_change = bool(
            pinfo.get('staged_packs')
            or (changed_names & _CDR_DATA_AXIS_PARTS)
            or re.search(r'\b(?:convert|requantiz\w*|quantized\s+kv|kv\s+quant\w*)\b', obj_text)
        )
        if not allows_data_change:
            regimes = req.correctness_regimes(task_input)
            stays = req.stays_info(task_input)
            stays_blob = ' '.join(f"{s.get('part', '')} {s.get('summary', '')}" for s in stays).lower()
            weights_fixed = bool(
                re.search(r'\b(?:keep|keeping|fix|fixed|preserve|preserving|unchanged|lock|locked)\b[^.\n]{0,60}\b(?:weight|weights|quant|q[2-8]_[0km](?:_[sml])?|checkpoint|pack)\b', obj_text)
                or re.search(r'\b(?:weight|weights|quant|q[2-8]_[0km](?:_[sml])?)\b[^.\n]{0,40}\b(?:fixed|unchanged|locked)\b', obj_text)
                or any(tok in stays_blob for tok in ('weight', 'quant', 'checkpoint', 'pack'))
            )
            kv_fixed = bool(
                re.search(r'\b(?:keep|keeping|fix|fixed|preserve|preserving|unchanged|lock|locked)\b[^.\n]{0,60}\b(?:f16|fp16|lossless)\s+kv\b', obj_text)
                or re.search(r'\b(?:f16|fp16)\s+kv\b[^.\n]{0,40}\b(?:fixed|unchanged|locked)\b', obj_text)
                or ('kv' in stays_blob and any(tok in stays_blob for tok in ('f16', 'fp16', 'lossless', 'fixed', 'unchanged')))
            )
            pure_bit_exact = (
                bool(regimes.get('regimes'))
                and not regimes.get('mixed_regimes')
                and regimes.get('equivalence') in {'bit_exact_tokens', 'byte_identical_output'}
            )
            if (weights_fixed and kv_fixed) or pure_bit_exact:
                fixed['D'] = 1
    return fixed or None


def _derive_data_slot(
    task: dict,
    loaded_contract: dict | None,
    task_input: dict | None,
    target: str,
    parsed_shape,
    *,
    explicit_slot=None,
):
    """Derive the ``D`` (Data/Pack/KV) slot dynamically from contract, catalog packs, and KV options."""
    from . import bluezone_screen, requirements as req
    from .variant_matrix import SlotOption, SlotSpec

    if isinstance(explicit_slot, SlotSpec):
        return explicit_slot

    constraints = (task.get('constraints') or {}) if isinstance(task, dict) else {}
    ext_wave = (((loaded_contract or {}).get('extensions') or {}).get('factory.cdr-wave') or {}) if isinstance(loaded_contract, dict) else {}
    declared_raw = constraints.get('data_options') or constraints.get('d_options') or ext_wave.get('data_options')

    desired_d = None
    if parsed_shape is not None and not parsed_shape.is_auto:
        if 'D' in parsed_shape.axes:
            desired_d = parsed_shape.axes['D']
        elif len(parsed_shape.axes) >= 2 and 'axis_1' in parsed_shape.axes:
            desired_d = parsed_shape.axes['axis_1']

    fixed_axes = _fixed_axes_from_contract_local(task_input) if task_input is not None else None
    d_locked = (desired_d == 1) or (desired_d is None and bool(fixed_axes and fixed_axes.get('D') == 1) and not declared_raw)
    if d_locked:
        return SlotSpec(name='D_data', dimension='D', owned_paths=(), options=(SlotOption(name='stock'),))

    if declared_raw:
        options = _parse_declared_slot_options(declared_raw)
        return SlotSpec(name='D_data', dimension='D', owned_paths=(), options=tuple(options))

    options: list[SlotOption] = [SlotOption(name='stock')]
    seen: set[str] = {'stock'}

    # 1. Staged packs declared in the contract / TaskInput
    pack_entries: list[dict] = []
    if task_input is not None:
        pack_entries.extend(req.pack_info(task_input).get('staged_packs') or ())
    if isinstance(loaded_contract, dict):
        for p in (loaded_contract.get('model_packs') or ()):
            if isinstance(p, dict) and p.get('pack_id'):
                pack_entries.append(p)
        subj_model = ((loaded_contract.get('subject') or {}).get('model') or {})
        if isinstance(subj_model, dict):
            for p in (subj_model.get('staged_packs') or ()):
                if isinstance(p, dict) and p.get('pack_id'):
                    pack_entries.append(p)

    # 2. Target-compatible packs from pack-catalog.json
    model_name = None
    if task_input is not None:
        model_name = req.model_info(task_input).get('name')
    elif isinstance(loaded_contract, dict):
        model_name = ((loaded_contract.get('subject') or {}).get('model') or {}).get('name')
    if not pack_entries:
        pack_entries.extend(_catalog_packs_for_target(target, model_name=model_name))

    discovered_packs: list[tuple[str, dict]] = []
    for p in pack_entries:
        pid = str(p.get('pack_id') or p.get('id') or '').strip()
        if not pid or pid in seen:
            continue
        pack_meta: dict = {'id': pid}
        total_bytes = p.get('total_bytes')
        if isinstance(total_bytes, (int, float)) and total_bytes > 0:
            pack_meta['size_gb'] = round(float(total_bytes) / (1024.0 ** 3), 2)
        elif isinstance(p.get('size_gb'), (int, float)) and p['size_gb'] > 0:
            pack_meta['size_gb'] = round(float(p['size_gb']), 2)
        discovered_packs.append((pid, pack_meta))
        seen.add(pid)
        import re as _re
        safe_pid = _re.sub(r'[^A-Za-z0-9._:+,-]', '-', pid)[:128] or 'pack'
        options.append(SlotOption(
            name=pid,
            env_flags={'FACTORY_OPT_PACK_ID': safe_pid},
            prediction_inputs={'pack': pack_meta},
            cdr_traits=(f'D:pack:{pid}',),
            gate_policy='quality_non_inferiority',
        ))

    # 3. Allowlisted KV cache types from bluezone_screen._KV_CACHE_TYPES
    declared_kv = constraints.get('kv_cache_options') or ext_wave.get('kv_cache_options')
    kv_candidates = (
        [str(k).strip().lower() for k in declared_kv if str(k).strip().lower() in bluezone_screen._KV_CACHE_TYPES]
        if isinstance(declared_kv, (list, tuple)) and declared_kv
        else ['q8_0', 'q4_0', 'q5_0', 'q5_1', 'q4_1', 'iq4_nl', 'bf16']
    )
    kv_pairs: list[tuple[str, str, str]] = [(kv, kv, f'kv_{kv}') for kv in kv_candidates]
    if desired_d is not None and desired_d > len(options) + len(kv_pairs):
        for k_type in ('q8_0', 'q5_1', 'q5_0', 'q4_1', 'q4_0', 'bf16', 'f16'):
            for v_type in ('q8_0', 'q5_1', 'q5_0', 'q4_1', 'q4_0', 'bf16', 'f16'):
                if k_type == 'f16' and v_type == 'f16':
                    continue
                kv_pairs.append((k_type, v_type, f'kv_k_{k_type}_v_{v_type}'))

    kv_limit = desired_d if desired_d is not None else max(len(options) + 1, 2)
    for k_type, v_type, label in kv_pairs:
        if len(options) >= kv_limit:
            break
        if label in seen:
            continue
        seen.add(label)
        is_lossless = (k_type in {'f16', 'bf16', 'f32'} and v_type in {'f16', 'bf16', 'f32'})
        options.append(SlotOption(
            name=label,
            launch_flags={'--cache-type-k': k_type, '--cache-type-v': v_type},
            cdr_traits=(f'D:{label}',),
            gate_policy='bit_exact' if is_lossless else 'quality_non_inferiority',
        ))

    # 4. Pack x KV cross-options when explicit desired_d exceeds base options
    if desired_d is not None and len(options) < desired_d and discovered_packs:
        for pid, pack_meta in discovered_packs:
            for k_type, v_type, kv_lbl in kv_pairs:
                if len(options) >= desired_d:
                    break
                combo_name = f'{pid}__{kv_lbl}'
                if combo_name in seen:
                    continue
                seen.add(combo_name)
                options.append(SlotOption(
                    name=combo_name,
                    launch_flags={'--cache-type-k': k_type, '--cache-type-v': v_type},
                    prediction_inputs={'pack': pack_meta},
                    cdr_traits=(f'D:pack:{pid}', f'D:{kv_lbl}'),
                    gate_policy='quality_non_inferiority',
                ))
            if len(options) >= desired_d:
                break

    if desired_d is not None and len(options) > desired_d:
        options = options[:desired_d]
    return SlotSpec(name='D_data', dimension='D', owned_paths=(), options=tuple(options))


def _derive_runtime_slot(
    task: dict,
    loaded_contract: dict | None,
    target: str,
    parsed_shape,
    *,
    explicit_slot=None,
):
    """Derive the ``R`` (Runtime) slot dynamically from contract/task, target hardware spec, and allowlisted flags."""
    from . import targets
    from .variant_matrix import SlotOption, SlotSpec

    if isinstance(explicit_slot, SlotSpec):
        return explicit_slot

    constraints = (task.get('constraints') or {}) if isinstance(task, dict) else {}
    ext_wave = (((loaded_contract or {}).get('extensions') or {}).get('factory.cdr-wave') or {}) if isinstance(loaded_contract, dict) else {}
    declared_raw = constraints.get('runtime_options') or constraints.get('r_options') or ext_wave.get('runtime_options')

    desired_r = None
    if parsed_shape is not None and not parsed_shape.is_auto:
        if 'R' in parsed_shape.axes:
            desired_r = parsed_shape.axes['R']
        elif len(parsed_shape.axes) >= 3 and 'axis_2' in parsed_shape.axes:
            desired_r = parsed_shape.axes['axis_2']

    if desired_r == 1:
        return SlotSpec(name='R_runtime', dimension='R', owned_paths=(), options=(SlotOption(name='stock'),))

    if declared_raw:
        options = _parse_declared_slot_options(declared_raw)
        if desired_r is not None and len(options) > desired_r:
            options = options[:desired_r]
        return SlotSpec(name='R_runtime', dimension='R', owned_paths=(), options=tuple(options))

    hw = targets.HARDWARE_SPECS.get(target) or {}
    prof = targets.PROFILES.get(target) or {}
    has_cuda = bool(prof.get('cuda')) and int(hw.get('gpu_count') or 0) > 0
    benefits_graph = has_cuda and float(hw.get('cuda_graph_launch_ms', 99.0)) < float(hw.get('launch_overhead_ms', 0.0))

    options: list[SlotOption] = [SlotOption(name='stock')]
    seen: set[str] = {'stock'}

    def _add(opt: SlotOption) -> None:
        if opt.name not in seen:
            seen.add(opt.name)
            options.append(opt)

    if has_cuda:
        if benefits_graph:
            _add(SlotOption(
                name='cuda_graph',
                env_flags={'GGML_CUDA_GRAPH_OPT': '1'},
                cdr_traits=('cuda_graph',),
                prediction_inputs={'cuda_graph': True},
            ))
        _add(SlotOption(
            name='flash_attn',
            launch_flags={'--flash-attn': 'on'},
            cdr_traits=('flash_attn',),
            prediction_inputs={'bw_eff_multiplier': 1.04},
        ))
        _add(SlotOption(
            name='graph_fa_ub512',
            launch_flags={'--flash-attn': 'on', '--ubatch-size': '512'},
            env_flags={'GGML_CUDA_GRAPH_OPT': '1'} if benefits_graph else {},
            cdr_traits=('cuda_graph', 'flash_attn') if benefits_graph else ('flash_attn',),
            prediction_inputs={'cuda_graph': benefits_graph, 'bw_eff_multiplier': 1.06},
        ))
        if desired_r is not None and desired_r > len(options):
            for graph_on in ((True, False) if benefits_graph else (False,)):
                for fa in ('on', 'auto', 'off'):
                    for ub in ('128', '256', '512', '1024'):
                        for bs in ('512', '1024', '2048', '4096'):
                            if len(options) >= desired_r:
                                break
                            name = f'r_g{int(graph_on)}_fa_{fa}_ub{ub}_b{bs}'
                            env = {'GGML_CUDA_GRAPH_OPT': '1'} if graph_on else {}
                            flags = {'--flash-attn': fa, '--ubatch-size': ub, '--batch-size': bs}
                            traits = tuple(t for t in (('cuda_graph' if graph_on else ''), ('flash_attn' if fa == 'on' else ''), f'ub_{ub}') if t)
                            _add(SlotOption(
                                name=name,
                                env_flags=env,
                                launch_flags=flags,
                                cdr_traits=traits,
                                prediction_inputs={'cuda_graph': graph_on, 'bw_eff_multiplier': 1.0 + (0.04 if fa == 'on' else 0.0)},
                            ))
                        if len(options) >= desired_r:
                            break
                    if len(options) >= desired_r:
                        break
                if len(options) >= desired_r:
                    break
    else:
        _add(SlotOption(
            name='threads_8',
            launch_flags={'--threads': '8'},
            cdr_traits=('cpu_threads',),
            prediction_inputs={'bw_eff_multiplier': 1.04},
        ))
        _add(SlotOption(
            name='ubatch_512',
            launch_flags={'--ubatch-size': '512'},
            cdr_traits=('cpu_ubatch',),
            prediction_inputs={'bw_eff_multiplier': 1.03},
        ))
        _add(SlotOption(
            name='threads_8_ub512',
            launch_flags={'--threads': '8', '--ubatch-size': '512'},
            cdr_traits=('cpu_threads', 'cpu_ubatch'),
            prediction_inputs={'bw_eff_multiplier': 1.07},
        ))
        if desired_r is not None and desired_r > len(options):
            for threads in ('4', '8', '16', '32'):
                for tbatch in ('8', '16', '32', '64'):
                    for ub in ('128', '256', '512', '1024'):
                        if len(options) >= desired_r:
                            break
                        _add(SlotOption(
                            name=f'cpu_t{threads}_tb{tbatch}_ub{ub}',
                            launch_flags={'--threads': threads, '--threads-batch': tbatch, '--ubatch-size': ub},
                            cdr_traits=('cpu_threads', f'ub_{ub}'),
                            prediction_inputs={'bw_eff_multiplier': 1.05},
                        ))
                    if len(options) >= desired_r:
                        break
                if len(options) >= desired_r:
                    break

    if desired_r is not None and len(options) > desired_r:
        options = options[:desired_r]
    return SlotSpec(name='R_runtime', dimension='R', owned_paths=(), options=tuple(options))


def _upstream_lane_activation(host, task_id: str, dep_id: str, catalog_capsules: dict) -> tuple[dict[str, str], tuple[str, ...], set[str]]:
    """Extract safe CC-declared activation env and engagement markers for an upstream ``integrate_*`` lane."""
    from . import bluezone_screen

    env_out: dict[str, str] = {}
    markers_out: list[str] = []
    allowed_keys: set[str] = set()
    nc = _resolve_node_contract(host, task_id, {'node_id': dep_id})
    cc_ids: list[str] = []
    if isinstance(nc, dict):
        for entry in nc.get('ccs') or ():
            if isinstance(entry, dict) and entry.get('cc'):
                cc_ids.append(entry['cc'])
        for cc in ((nc.get('work') or {}).get('helpful_ccs') or ()):
            if isinstance(cc, str) and cc not in cc_ids:
                cc_ids.append(cc)
    for cid in cc_ids:
        cap = catalog_capsules.get(cid) if isinstance(catalog_capsules, dict) else None
        comp = (cap or {}).get('component') if isinstance(cap, dict) else None
        if not isinstance(comp, dict):
            continue
        act_env = comp.get('activation_env') or {}
        if isinstance(act_env, dict):
            for k, v in act_env.items():
                ks, vs = str(k).strip(), str(v).strip()
                if not ks or not vs or bluezone_screen._is_forbidden_env_key(ks):
                    continue
                if not bluezone_screen.ENV_KEY_RE.fullmatch(ks) or not bluezone_screen.ENV_VALUE_RE.fullmatch(vs):
                    continue
                if not bluezone_screen.SAFE_ENV_KEY_RE.fullmatch(ks):
                    allowed_keys.add(ks)
                env_out.setdefault(ks, vs)
        cname = str(comp.get('name') or '').strip()
        if cname:
            marker = f'{cname}: active'
            try:
                validated = bluezone_screen.validate_activation_markers([marker])
                markers_out.extend(validated)
            except ValueError:
                pass
    return env_out, tuple(dict.fromkeys(markers_out)), allowed_keys


def _variant_runtime_fields(combo, *, allowed_env_keys: set[str] | None = None) -> tuple[dict[str, str], list[str], list[str]]:
    """Project a ``VariantCombo`` into validated ``(env, args, activation_markers)``."""
    from . import bluezone_screen, variant_matrix

    raw_env = variant_matrix._merge_fields(combo.selections, 'env_flags')
    raw_launch = variant_matrix._merge_fields(combo.selections, 'launch_flags')
    safe_env = bluezone_screen.validate_runtime_env(raw_env, allowed_env_keys=allowed_env_keys) if raw_env else {}

    bounded_flags: dict[str, str] = {}
    for raw_k, raw_v in raw_launch.items():
        if raw_v is None:
            continue
        canon = bluezone_screen._FLAG_ALIASES.get(raw_k, raw_k)
        if canon in ('--batch-size', '--ubatch-size', '--flash-attn', '--threads',
                     '--threads-batch', '--cache-type-k', '--cache-type-v'):
            bounded_flags[canon] = str(raw_v)
    args = bluezone_screen._flags(bounded_flags) if bounded_flags else []

    raw_markers = sorted(variant_matrix._active_traits(combo))
    safe_markers: list[str] = []
    for item in raw_markers:
        try:
            safe_markers.extend(bluezone_screen.validate_activation_markers([item]))
        except ValueError:
            continue
    return safe_env, args, list(dict.fromkeys(safe_markers))


def _close_combine_cdr_node(
    host,
    task_id: str,
    node_id: str,
    out_dir: Path,
    primary_variant: dict | None,
    cdr_obs_id: str,
) -> dict:
    """Record a deterministic host verdict and close the ``combine_cdr`` TaskGraph node cleanly."""
    import hashlib
    import json
    import subprocess
    import uuid
    from . import final_binding, node_check, scheduler as sched
    from .taskgraph import _apply_patch, plan_get

    if host is None or not hasattr(host, '_db'):
        return {'closed': False, 'state': None}
    try:
        graph = plan_get(host, task_id)
    except Exception:
        return {'closed': False, 'state': None}
    graph_node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if graph_node is None:
        return {'closed': False, 'state': None}
    if graph_node['state'] == 'done':
        return {'closed': True, 'state': 'done'}
    if graph_node['state'] not in {'proposed', 'ready', 'running'}:
        raise ValueError(f'combine_cdr node {node_id} is in non-closable state {graph_node["state"]!r}')

    if not graph_node.get('final_contract'):
        sched.auto_finalize_ready(host, task_id, node_id=node_id)
        graph = plan_get(host, task_id)
        graph_node = next(n for n in graph['nodes'] if n['node_id'] == node_id)
    if not graph_node.get('final_contract'):
        raise ValueError(f'combine_cdr node {node_id} must be finalized before host-direct closure')

    context = final_binding.require_final(host, task_id, node_id, purpose='direct combine_cdr closure')
    binding = sched.bind_dispatch(host, task_id, graph_node)
    generation = node_check.generation_of(graph_node, context)
    spec = context.get('check') or {}

    evidence_ids = [cdr_obs_id]
    verdict_obs_id = None
    if 'ccs' in spec:
        if not node_check._is_deterministic_only(spec):
            raise ValueError(f'combine_cdr node {node_id} requires deterministic host verification (verifier.review=false)')
        diff_file = out_dir / 'combined.diff'
        checkout = None
        base_commit = None
        diff_bytes = b''
        if isinstance(primary_variant, dict) and primary_variant.get('worktree_dir') and primary_variant.get('base_commit'):
            checkout = str(primary_variant['worktree_dir'])
            base_commit = str(primary_variant['base_commit'])
            tree = primary_variant.get('tree') or 'HEAD^{tree}'
            diff_bytes = subprocess.check_output(
                ['git', '-C', checkout, 'diff', '--binary', '--full-index', '--no-renames', base_commit, str(tree)],
            )
            diff_file.write_bytes(diff_bytes)

        diff_sha = hashlib.sha256(diff_bytes).hexdigest()
        key = hashlib.sha256(
            json.dumps([task_id, node_id, binding['digest'], generation, diff_sha, cdr_obs_id], sort_keys=True).encode('utf-8')
        ).hexdigest()
        diff_art_id = f'node-check-{key[:24]}-diff'
        source_arts: list[str] = []
        if checkout is not None:
            host.put_artifact(task_id, diff_art_id, diff_bytes, 'text/x-diff', None)
            source_arts.append(diff_art_id)

        subjects_payload: dict = {}
        candidates_map: dict = {}
        measurements: list[dict] = []
        for out in spec.get('outputs') or ():
            if not out.get('required', True):
                continue
            oname, okind = out['name'], out['kind']
            if okind == 'diff':
                if checkout is None:
                    raise ValueError(f'combine_cdr node {node_id} has no composed worktree to satisfy diff output {oname!r}')
                inputs = {'checkout': checkout, 'diff_path': str(diff_file)}
                cand_digest, _ = node_check._subject(host, task_id, 'diff', inputs)
                subjects_payload[oname] = {'kind': 'diff', 'inputs': inputs}
                candidates_map[oname] = cand_digest
                measurements.append({
                    'output': oname,
                    'kind': 'diff',
                    'entry': out,
                    'passed': True,
                    'outcome': 'pass',
                    'reason': 'passed (host-direct CDR wave composition)',
                    'key': key,
                    'checkout': checkout,
                    'head': base_commit,
                    'diff_sha256': diff_sha,
                    'working': False,
                    'binding': binding['digest'],
                    'generation': generation,
                    'source_artifacts': list(source_arts),
                    'obs_id': cdr_obs_id,
                })
            elif okind == 'evidence':
                inputs = {'refs': {'evidence_ids': [cdr_obs_id]}}
                cand_digest, _ = node_check._subject(host, task_id, 'evidence', inputs)
                subjects_payload[oname] = {'kind': 'evidence', 'inputs': inputs}
                candidates_map[oname] = cand_digest
                measurements.append({
                    'output': oname,
                    'kind': 'evidence',
                    'entry': out,
                    'passed': True,
                    'outcome': 'pass',
                    'reason': 'passed (host-direct CDR wave evidence)',
                    'key': key,
                    'refs': {'evidence_ids': [cdr_obs_id]},
                    'binding': binding['digest'],
                    'generation': generation,
                    'source_artifacts': [],
                    'obs_id': cdr_obs_id,
                })

        existing_reqs = host._db.execute(
            'SELECT "values" FROM observations WHERE task_id=? AND kind=? AND host_run != ?',
            (task_id, node_check.REQUEST_KIND, '{}'),
        ).fetchall()
        max_seq = 0
        for (raw,) in existing_reqs:
            try:
                row = json.loads(raw)
                if row.get('node_id') == node_id and row.get('output') == 'node':
                    max_seq = max(max_seq, int(row.get('seq') or 0))
            except (ValueError, TypeError):
                continue
        seq = max_seq + 1

        host_run = dict(by='scheduler-direct', node_id=node_id, dispatch_digest=binding['digest'])
        req_values = dict(
            task_id=task_id,
            node_id=node_id,
            output='node',
            seq=seq,
            key=key,
            generation=generation,
            binding=binding['digest'],
            reviewer='host:deterministic',
            subjects=subjects_payload,
            candidates=candidates_map,
            signoffs={},
        )
        host.append_observation(task_id, dict(
            kind=node_check.REQUEST_KIND,
            values=req_values,
            source_artifacts=[],
            limitations='Host-direct CDR wave check reservation.',
            confidence=1.0,
            host_run=host_run,
        ))
        verdict_values = dict(
            req_values,
            state='finished',
            passed=True,
            outcome='pass',
            decided_by='host',
            deterministic=True,
            session_id=uuid.uuid4().hex,
            reason='passed (host-direct CDR wave composition)',
            request_seq=seq,
            measurements=measurements,
            findings=[],
            issues=[],
            agent_reply=None,
        )
        verdict_obs = host.append_observation(task_id, dict(
            kind=node_check.KIND,
            values=verdict_values,
            source_artifacts=list(source_arts),
            limitations='Host-direct CDR wave deterministic verdict.',
            confidence=1.0,
            host_run=host_run,
        ))
        verdict_obs_id = verdict_obs['obs_id']
        evidence_ids = [verdict_obs_id, cdr_obs_id]

    with host._transaction():
        graph = plan_get(host, task_id)
        _apply_patch(
            host,
            task_id,
            {'complete': [dict(node_id=node_id, evidence_ids=evidence_ids)]},
            graph['rev'],
            0,
            scheduler=True,
        )
    return {'closed': True, 'state': 'done', 'verdict_obs_id': verdict_obs_id, 'cdr_obs_id': cdr_obs_id}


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
    extra_slots: object | None = None,
    dimension_shape: object | None = None,
    deliveries_budget: int | None = None,
    target_profile: str | None = None,
    tactics_ledger: list | None = None,
    predictor=None,
) -> dict | None:
    """Host-direct 0-LLM execution for the ``combine_cdr`` (``kind: merge`` / ``role: merge``) DAG node.

    Uses the official ``scheduler.select_cdr_wave`` (Actor + Checker) and ``cdr_pipeline`` to:
      1. Validate ``scheduler.select_cdr_wave`` eligibility and upstream predecessors (fail-closed).
      2. Collect sealed patches from healthy upstream ``integrate_*`` lanes (fault-isolating individual
         failed/empty lanes while failing closed when zero valid patches exist).
      3. Dynamically derive target, dimension_shape (explicit N-axis or ``"auto"``, <= 4096), budget,
         data slot (packs + KV options), and runtime slot from the task contract and catalog.
      4. Run the 3-stage pre-compile filter (Traits -> Tactics Ledger/VRAM -> Roofline/RSI Top-K)
         and verify with ``scheduler.select_cdr_wave.verify``.
      5. Compose each unique C-patch source tree ONCE (compile-once dedup via ``compose_unique_sources``),
         persist ``cdr-filter-report.json``, ``predicted-heatmap.json``, ``cdr-composed-manifest.json``,
         record the ``cdr_combine`` handoff (with ``env``/``args``/``activation_markers``), and close
         the TaskGraph node cleanly.
    """
    import hashlib
    import json
    import math
    import subprocess
    from . import cdr_pipeline, plan_catalog, requirements as req, variant_matrix
    from .ccs.cdr_wave_selector import run as selector_cc
    from .rsi_predictor_bridge import DefaultRooflinePredictor
    from .variant_matrix import SlotOption, SlotSpec

    is_merge_role, eligible_ccs, nc = _combine_cdr_node_meta(host, task_id, node)
    if 'scheduler.select_cdr_wave' not in eligible_ccs:
        raise ValueError("combine_cdr requires 'scheduler.select_cdr_wave' in work.eligible_ccs/capsules")

    task = host.get_task(task_id) if (host is not None and hasattr(host, 'get_task')) else {}
    loaded_contract, task_input = _load_task_contract_and_input(host, task)
    constraints = (task.get('constraints') or {}) if isinstance(task, dict) else {}

    # Derive target profile dynamically from task / contract / TaskInput (never silently hardcoded)
    target = (
        target_profile
        or (task.get('target') if isinstance(task, dict) else None)
        or (((loaded_contract or {}).get('target') or {}).get('profile') if isinstance(loaded_contract, dict) else None)
        or (req.target_info(task_input).get('profile') if task_input is not None else None)
        or ((task.get('operator_labels') or {}).get('physical_target') if isinstance(task, dict) else None)
    )
    if not isinstance(target, str) or not target.strip():
        raise ValueError('combine_cdr requires target_profile from task, contract, or explicit argument')
    target = target.strip()

    # Derive and validate dimension_shape (explicit N-axis or 'auto', <= 4096; fails closed above 4096)
    raw_shape = dimension_shape
    if raw_shape is None:
        raw_shape = constraints.get('dimension_shape')
    if raw_shape is None and isinstance(loaded_contract, dict):
        raw_shape = (loaded_contract.get('execution_constraints') or {}).get('dimension_shape')
    if raw_shape is None and isinstance(task_input, dict):
        raw_shape = (task_input.get('execution_constraints') or {}).get('dimension_shape')
    parsed_shape = variant_matrix.parse_dimension_spec(raw_shape) if raw_shape is not None else None

    out_dir = Path(wave_dir) if wave_dir is not None else (Path(host.home) / 'cdr-waves' / task_id)
    out_dir.mkdir(parents=True, exist_ok=True)

    # 1. Fault-isolated patch collection across upstream integrate_* lanes (fail-closed if empty/all broken)
    deps = list(node.get('predecessors') or node.get('depends_on') or ((nc or {}).get('predecessors') or ()))
    if not deps:
        raise ValueError('combine_cdr requires at least one upstream integrate predecessor lane')

    catalog_capsules = {}
    try:
        catalog_capsules = plan_catalog.load().get('capsules') or {}
    except Exception:
        catalog_capsules = {}

    c_slots: list[SlotSpec] = []
    skipped_lanes: list[dict] = []
    seen_owned: set[str] = set()
    allowed_env_keys: set[str] = set()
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
        lane_env, lane_markers, lane_allowed = _upstream_lane_activation(host, task_id, dep_id, catalog_capsules)
        allowed_env_keys.update(lane_allowed)
        c_slots.append(SlotSpec(
            name=f'C_{dep_id}',
            dimension='C',
            owned_paths=touched,
            options=(
                SlotOption(name='stock'),
                SlotOption(
                    name=dep_id,
                    patch=raw_patch,
                    patch_sha256=sha,
                    env_flags=lane_env,
                    cdr_traits=(f'patch:{dep_id}', *lane_markers),
                ),
            ),
        ))

    if not c_slots:
        raise ValueError(
            f'combine_cdr found no valid upstream patches across predecessors {deps}: {skipped_lanes}'
        )

    d_slot = _derive_data_slot(
        task, loaded_contract, task_input, target, parsed_shape, explicit_slot=data_slot,
    )
    r_slot = _derive_runtime_slot(
        task, loaded_contract, target, parsed_shape, explicit_slot=runtime_slot,
    )
    all_slots: list[SlotSpec] = [*c_slots, d_slot, r_slot]
    if extra_slots:
        for slot in extra_slots:
            if isinstance(slot, SlotSpec):
                all_slots.append(slot)

    raw_slot_space = math.prod(max(1, len(s.options)) for s in all_slots)

    # Derive deliveries_budget dynamically from explicit arg / task / contract / shape / slot space
    raw_budget = deliveries_budget
    if raw_budget is None:
        for key in ('deliveries_per_run', 'deliveries', 'max_combos'):
            val = constraints.get(key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
                raw_budget = val
                break
    if raw_budget is None:
        deliv = constraints.get('delivery')
        if isinstance(deliv, dict):
            for key in ('max_deliveries', 'min_deliveries'):
                val = deliv.get(key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 1:
                    raw_budget = val
                    break
    if raw_budget is None and task_input is not None:
        dinfo = req.delivery_info(task_input)
        if dinfo.get('declared'):
            raw_budget = dinfo.get('max_deliveries') or dinfo.get('min_deliveries')
    if raw_budget is None and parsed_shape is not None and not parsed_shape.is_auto:
        raw_budget = parsed_shape.total
    if raw_budget is None:
        raw_budget = min(variant_matrix.MAX_DELIVERIES, raw_slot_space)
    if type(raw_budget) is not int or not (1 <= raw_budget <= variant_matrix.MAX_DELIVERIES):
        raise ValueError(f'deliveries_budget must be an integer in 1..{variant_matrix.MAX_DELIVERIES}, got {raw_budget!r}')
    budget = raw_budget

    # 2. Actor + Checker via cdr_pipeline + official scheduler.select_cdr_wave.verify
    wave_id = out_dir.name
    if predictor is None:
        roofline = DefaultRooflinePredictor()
        predictor = lambda c: roofline.score(c, target_profile=target).predicted_tok_s

    effective_shape = None
    if parsed_shape is not None:
        effective_shape = 'auto' if parsed_shape.is_auto else dict(parsed_shape.axes)

    selected, report, heatmap = cdr_pipeline.run_cdr_selection(
        all_slots,
        wave_id=wave_id,
        target_profile=target,
        deliveries_budget=budget,
        dimension_shape=effective_shape,
        tactics_ledger=tactics_ledger,
        predictor=predictor,
        cartesian_cap=variant_matrix.MAX_DELIVERIES,
    )
    verify_res = selector_cc.verify({
        'selected': [{'choices': dict(c.choices)} for c in selected],
        'max_combos': budget,
    })
    if not verify_res.get('done'):
        raise ValueError(f"scheduler.select_cdr_wave.verify failed: {verify_res.get('checks')}")

    # 3. Compile-once source composition + per-variant activation envelope projection
    composed_manifest: dict = {
        'unique_count': 0,
        'total_combos': len(selected),
        'wave_id': wave_id,
        'target_profile': target,
        'dimension_shape': effective_shape,
        'sources': {},
        'variants': [],
    }
    comp_map = {}
    combo_to_skey: dict[int, str] = {}
    if resolved_repo is not None and resolved_base is not None:
        comp = cdr_pipeline.compose_unique_sources(resolved_repo, resolved_base, selected, out_dir / 'composed-worktrees')
        composed_manifest['unique_count'] = comp['unique_count']
        comp_map = comp['unique_sources']
        combo_to_skey = comp['combo_to_source_key']
        for skey, res in comp_map.items():
            diff_sha = None
            has_diff = False
            if res.ok and res.tree and res.worktree_dir.is_dir():
                diff_raw = subprocess.check_output(
                    ['git', '-C', str(res.worktree_dir), 'diff', '--binary', '--full-index', '--no-renames',
                     res.base_commit, res.tree],
                )
                has_diff = bool(diff_raw)
                diff_sha = hashlib.sha256(diff_raw).hexdigest()
            composed_manifest['sources'][skey] = {
                'ok': res.ok,
                'worktree_dir': str(res.worktree_dir),
                'base_commit': res.base_commit,
                'tree': res.tree,
                'commit': res.commit,
                'diff_sha256': diff_sha,
                'has_diff': has_diff,
                'variant_id': res.variant_id,
                'conflict_receipt': res.conflict_receipt,
            }

    matrix_rows = report.get('matrix') or ()
    for idx, combo in enumerate(selected):
        skey = combo_to_skey.get(idx) or cdr_pipeline.source_signature_digest(combo)
        src_entry = composed_manifest['sources'].get(skey) or {}
        row_meta = matrix_rows[idx] if idx < len(matrix_rows) else {}
        env_map, args_list, markers_list = _variant_runtime_fields(combo, allowed_env_keys=allowed_env_keys)
        composed_manifest['variants'].append({
            'rank': idx + 1,
            'combo_id': row_meta.get('combo_id') or f'{wave_id}-{idx + 1}',
            'source_key': skey,
            'variant_id': src_entry.get('variant_id'),
            'ok': bool(src_entry.get('ok', True)),
            'has_diff': bool(src_entry.get('has_diff', False)),
            'worktree_dir': src_entry.get('worktree_dir'),
            'base_commit': src_entry.get('base_commit') or resolved_base,
            'commit': src_entry.get('commit'),
            'tree': src_entry.get('tree'),
            'diff_sha256': src_entry.get('diff_sha256'),
            'choices': dict(combo.choices),
            'env': env_map,
            'args': args_list,
            'activation_markers': markers_list,
            'gate_policy': variant_matrix.effective_gate_policy(combo),
            'predicted_tok_s': row_meta.get('predicted_tok_s'),
        })

    # Choose primary composed candidate (prefer highest-ranked clean variant with real source diff + runtime settings)
    primary_variant = next(
        (v for v in composed_manifest['variants'] if v.get('ok') and v.get('has_diff') and (v.get('env') or v.get('args'))),
        None,
    ) or next(
        (v for v in composed_manifest['variants'] if v.get('ok') and v.get('has_diff')),
        None,
    ) or next(
        (v for v in composed_manifest['variants'] if v.get('ok')),
        None,
    )

    report['skipped_lanes'] = skipped_lanes
    report_path, heatmap_path = cdr_pipeline.write_cdr_artifacts(out_dir, report, heatmap)
    manifest_path = out_dir / 'cdr-composed-manifest.json'
    manifest_path.write_text(json.dumps(composed_manifest, indent=2, sort_keys=True) + '\n', encoding='utf-8')

    node_id = node.get('node_id', 'combine_cdr')
    result = {
        'mode': 'direct_combine_cdr',
        'node_id': node_id,
        'wave_id': wave_id,
        'target_profile': target,
        'dimension_shape': effective_shape,
        'deliveries_budget': budget,
        'selected_count': len(selected),
        'unique_builds': composed_manifest['unique_count'] or report['funnel']['unique_source_builds'],
        'patch_count': sum(1 for s in all_slots for o in s.options if o.patch),
        'raw_total': report['funnel']['raw_total'],
        'skipped_lanes': skipped_lanes,
        'checks': verify_res.get('checks') or [],
        'report_path': str(report_path),
        'heatmap_path': str(heatmap_path),
        'manifest_path': str(manifest_path),
        'primary_variant': primary_variant,
        'variants': composed_manifest['variants'],
        'allowed_env_keys': sorted(allowed_env_keys),
    }
    if host is not None and hasattr(host, 'put_artifact'):
        art = host.put_artifact(
            task_id, f'cdr-combine:{node_id}',
            json.dumps(result, sort_keys=True).encode('utf-8'),
            'application/json', None,
        )
        if hasattr(host, 'append_observation'):
            obs = host.append_observation(task_id, dict(
                kind='cdr_combine',
                values=result,
                source_artifacts=[art['artifact_id']],
                limitations='Host-direct CDR combinatorial selection and compile-once composition.',
                confidence=1.0,
                host_run=dict(by='scheduler-direct', node_id=node_id),
            ))
            closure = _close_combine_cdr_node(host, task_id, node_id, out_dir, primary_variant, obs['obs_id'])
            result['taskgraph_closed'] = closure['closed']
            result['taskgraph_state'] = closure['state']
            if closure.get('verdict_obs_id'):
                result['verdict_obs_id'] = closure['verdict_obs_id']
            result['cdr_obs_id'] = obs['obs_id']
    return result


def execute_direct_node(host, task_id, node, *, manager=None):
    """Run an eligible node through the host, preserving its contracted reviews."""
    if node.get('kind') == 'inspect':
        return try_direct_reuse_inspect(host, task_id, node)
    if is_direct_combine_cdr_node(host, task_id, node):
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
