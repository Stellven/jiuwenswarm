"""Host-direct zero-LLM execution for deterministic non-agent CCs and custody delivery nodes.

Not all CCs need an agent turn: coding/research CCs benefit from agent builders, while
deterministic operations (cross-run read-only inspect reuse, verified source-diff delivery
to Lab Manager) execute directly in host Python in milliseconds with zero model calls.
"""
from __future__ import annotations

import tempfile
from pathlib import Path


def latest_kernel_profile(host, task_ids, *, target=None):
    """Load the latest valid Lab profile from Scheduler-readable task reports."""
    import json
    from .kernel_profiler import profile_artifact

    store = getattr(host, "_store", host)
    if not task_ids:
        return None
    parameters = ",".join("?" for _ in task_ids)
    rows = store._db.execute(
        f"""SELECT task_id, obs_id, "values", source_artifacts FROM observations
            WHERE task_id IN ({parameters}) AND kind='lab_report'
            AND json_extract("values", '$.valid') = 1
            AND EXISTS (SELECT 1 FROM json_each(source_artifacts)
                        WHERE value LIKE '%:kernel-profile.json')
            ORDER BY created DESC, rowid DESC LIMIT 32""",
        tuple(task_ids),
    )
    for task_id, obs_id, values, artifacts in rows:
        if evidence := profile_artifact(store, task_id, json.loads(artifacts), target=target):
            return dict(evidence, task_id=task_id, observation_id=obs_id, request_id=json.loads(values)["request_id"])
    return None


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


def try_direct_reuse_inspect(host, task_id, node):
    """SC-07: Auto-complete a read-only inspect node from a compatible cross-run receipt (0 LLM turns)."""
    if node.get('kind') != 'inspect' or node.get('state') not in {'proposed', 'ready', 'running'}:
        return None
    from .scheduler import check_cross_run_reuse
    from .taskgraph import plan_get, _apply_patch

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
        if preferred_arm not in cand_arms and len(cand_arms) != 1:
            return None
        cand_arm = preferred_arm if preferred_arm in cand_arms else cand_arms[0]
        baseline_arms = _cv2.arms_for(loaded_contract, ['baseline', 'reference']) if isinstance(loaded_contract, dict) else []

        checks = (loaded_contract.get('correctness') or {}).get('checks', [])
        required_baselines = {arm for check in checks
                              for arm in _cv2.arms_for(loaded_contract, check.get('applies_to', []))
                              if arm in baseline_arms}
        baseline_subject = (task.get('source') or {}).get('baseline_subject')
        if required_baselines and (len(required_baselines) != 1 or not isinstance(baseline_subject, dict)):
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
        if required_baselines:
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


def execute_direct_node(host, task_id, node, *, manager=None):
    """Run any eligible non-agent node deterministically in host Python (0 LLM turns)."""
    if node.get('kind') == 'inspect':
        return try_direct_reuse_inspect(host, task_id, node)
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
    known = catalog()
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

    if ordered_allowed and hasattr(getattr(host, "_store", host), "_db"):
        constraints = task.get("execution_constraints") or task.get("constraints") or {}
        if evidence := latest_kernel_profile(host, ordered_allowed, target=constraints.get("target_profile")):
            profile = evidence.pop("profile")
            context["kernel_profile"] = dict(
                evidence, profiler_tier=profile["profiler_tier"], bottleneck_class=profile["bottleneck_class"],
                top_kernels=[dict(row, name=row["name"][:150]) for row in profile["top_kernels"][:5]],
                recommended_cc_targets=profile["recommended_cc_targets"],
                timing_source=profile.get("provenance", {}).get("timing_source"),
            )

    if node.get('kind') == 'deliver' and task.get('task_id'):
        from .scheduler import _host_records

        for obs_id, failure, _ in reversed(_host_records(host, task['task_id'], 'direct_delivery_failure')):
            if (failure['node_id'], failure['final_contract'], failure['generation']) == (
                    node.get('node_id'), node.get('final_contract'), node.get('checks_after')):
                context['direct_delivery_failure'] = dict(failure, obs_id=obs_id)
                break
    return context
