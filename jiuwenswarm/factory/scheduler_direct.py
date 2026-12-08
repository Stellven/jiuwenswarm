"""Host-direct zero-LLM execution for deterministic non-agent CCs and custody delivery nodes.

Not all CCs need an agent turn: coding/research CCs benefit from agent builders, while
deterministic operations (cross-run read-only inspect reuse, verified source-diff delivery
to Lab Manager) execute directly in host Python in milliseconds with zero model calls.
"""
from __future__ import annotations

from pathlib import Path


def _upstream_diff_receipt(host, task_id, node):
    """Find an accepted upstream source_workbench diff receipt (base_commit, head_tree, checkout)."""
    from .taskgraph import plan_get
    graph = plan_get(host, task_id)
    nodes = {n['node_id']: n for n in graph['nodes']}
    task = host.get_task(task_id)
    default_checkout = (task.get('source') or {}).get('checkout') or (task.get('workspace') or {}).get('root')
    default_base = (task.get('source') or {}).get('pre_integration_commit')
    for dep_id in node.get('depends_on') or ():
        dep = nodes.get(dep_id)
        if not dep or dep.get('state') != 'done':
            continue
        for obs_id in reversed(dep.get('evidence_ids') or ()):
            obs = host.get_observation(task_id, obs_id) if hasattr(host, 'get_observation') else None
            if obs is None:
                row = host._db.execute(
                    'SELECT "values" FROM observations WHERE task_id=? AND obs_id=?',
                    (task_id, obs_id),
                ).fetchone()
                if row:
                    import json
                    obs = {'values': json.loads(row[0])}
            if not obs:
                continue
            vals = obs.get('values') or {}
            # Direct verify_change receipt or check measurement carrying receipt/diff metadata
            if vals.get('base_commit') and vals.get('head_tree'):
                return dict(
                    checkout=vals.get('checkout') or default_checkout,
                    base_commit=vals['base_commit'],
                    head_tree=vals['head_tree'],
                    diff_sha256=vals.get('diff_sha256'),
                    paths=vals.get('paths', []),
                )
            for m in vals.get('measurements') or ():
                out = (m.get('verifier') or {}).get('outputs') or {}
                rec = out.get('receipt') if isinstance(out.get('receipt'), dict) else None
                if rec and rec.get('base_commit') and rec.get('head_tree'):
                    return dict(
                        checkout=rec.get('checkout') or default_checkout,
                        base_commit=rec['base_commit'],
                        head_tree=rec['head_tree'],
                        diff_sha256=rec.get('diff_sha256'),
                        paths=rec.get('paths', []),
                    )
            if vals.get('head') and vals.get('head_tree') and vals.get('diff_sha256') and default_checkout and default_base:
                return dict(
                    checkout=default_checkout,
                    base_commit=default_base,
                    head_tree=vals['head_tree'],
                    diff_sha256=vals.get('diff_sha256'),
                    paths=[],
                )
    return None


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
    receipt = _upstream_diff_receipt(host, task_id, node)
    if (not receipt or not receipt.get('checkout') or not receipt.get('base_commit')
            or not receipt.get('head_tree')):
        return None
    if not Path(receipt['checkout']).is_dir():
        return None

    try:
        from . import contract as _contract, contract_v2 as _cv2
        loaded_contract = _contract.load(task['contract_id']) if task.get('contract_id') else None
        cand_arms = _cv2.arms_for(loaded_contract, ['candidate']) if isinstance(loaded_contract, dict) else []
        if not cand_arms and isinstance(loaded_contract, dict):
            cand_arms = _cv2.arms_for(loaded_contract, ['combined'])
        if not cand_arms:
            return None
        preferred_arm = node.get('arm') if isinstance(node.get('arm'), str) else None
        cand_arm = preferred_arm if preferred_arm in cand_arms else cand_arms[0]
        baseline_arms = _cv2.arms_for(loaded_contract, ['baseline']) if isinstance(loaded_contract, dict) else []

        lm = manager or LabManager(host)
        bundle = lm.source_bundle(
            task_id,
            checkout=receipt['checkout'],
            base=receipt['base_commit'],
            recipe='source-only',
            receipt=receipt,
            include_base=True,
        )
        subjects = {'candidate': bundle['subject']}
        arm_subjects = {cand_arm: 'candidate'}
        baseline_subject = (task.get('source') or {}).get('baseline_subject')
        if baseline_arms:
            if isinstance(baseline_subject, dict) and baseline_subject != bundle['subject']:
                subjects['baseline'] = baseline_subject
                arm_subjects[baseline_arms[0]] = 'baseline'
            else:
                # If the contract requests a comparison against a baseline arm, do not
                # fabricate one pointing at the candidate; require a distinct baseline.
                tests = loaded_contract.get('tests') or []
                needs_baseline_cmp = any(
                    isinstance(t, dict)
                    and (
                        set(t.get('arms') or ()) & (set(baseline_arms) | {'baseline'})
                        or t.get('compare_to') in (set(baseline_arms) | {'baseline'})
                    )
                    for t in tests
                )
                if needs_baseline_cmp:
                    return None
        draft = lm.draft_task(
            task_id,
            arm_subjects,
            subjects,
            purpose=node.get('objective') or node.get('title') or 'source delivery',
        )
        if not isinstance(draft, dict) or draft.get('problems') or not draft.get('lab_task'):
            return None
        composed = lm.compose(task_id, draft['lab_task'], node_id=node['node_id'])
        _sched.bind_dispatch(host, task_id, node)
        from .parallel import worktree_key
        branch_tag = worktree_key(node)
        idem_key = f'{task_id}:{branch_tag}:{(receipt.get("head_tree") or bundle["sha256"])[:12]}'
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
    except Exception:
        return None


def execute_direct_node(host, task_id, node, *, manager=None):
    """Run any eligible non-agent node deterministically in host Python (0 LLM turns)."""
    if node.get('kind') == 'inspect':
        return try_direct_reuse_inspect(host, task_id, node)
    if node.get('kind') == 'deliver':
        return try_direct_source_deliver(host, task_id, node, manager=manager)
    return None


def build_agent_context(host, task, node, final=None):
    """Build compact, high-signal context for coding/research agents (better utilization, less waste).

    Surfaces:
    - callable_tools: actor-callable tools on bound CCs (e.g. locate_hooks, local_patch_check, verify_change)
    - prior_lessons: recent cross-run lab outcomes & stable failures so agents never repeat dead ends
    - branch_role: explicit hypothesis/differentiation for multi-delivery concurrent branches
    """
    from .scheduler import catalog
    known = catalog()
    callable_tools = {}
    for entry in (final or {}).get('ccs') or ():
        cc_id = entry.get('cc')
        info = known.get(cc_id) or {}
        roles = info.get('capability_roles') or {}
        actor_caps = sorted(cap for cap, aud in roles.items() if aud in {'actor', 'both'})
        if actor_caps:
            callable_tools[cc_id] = actor_caps

    prior_lessons = []
    try:
        from .controller import read_tasks
        cur_tid = task.get('task_id')
        allowed_tasks = set(read_tasks(task))
        if cur_tid:
            allowed_tasks.add(cur_tid)
        if hasattr(host, 'readable'):
            scoped_allowed = set(host.readable)
            if getattr(host, 'task_id', None):
                scoped_allowed.add(host.task_id)
            allowed_tasks &= scoped_allowed
        ordered_allowed = sorted(allowed_tasks)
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

    mimo_hint = None
    text = f'{task.get("objective", "")} {task.get("contract_id", "")}'.lower()
    if any(tok in text for tok in ('mimo', 'spark', 'moe', 'ggml_mul_mat_id')):
        mimo_hint = dict(
            target='dgx-spark-gb10 (ARM64, SM121, 121 GiB unified RAM, 16 GiB runtime reserve)',
            engine_base='llama.cpp @ 9048bad (ggml-cpu.c:ggml_compute_forward_mul_mat_id, llama-graph.cpp:build_moe_ffn, ggml-cuda/mmid.cu)',
            boundary='Produce a clean source diff + verify_change receipt; Lab Manager owns ARM64 build, hooks, and Spark evaluation.',
        )
    return dict(
        callable_tools=callable_tools,
        prior_lessons=prior_lessons[:5],
        branch=(node['branch'].get('hypothesis') if isinstance(node.get('branch'), dict) else node.get('branch')),
        branch_id=node.get('node_id'),
        branch_objective=node.get('objective') or node.get('title'),
        deterministic_verify=bool(final and not (final.get('verifier') or {}).get('review', True)),
        **({'mimo_context': mimo_hint} if mimo_hint else {}),
    )
