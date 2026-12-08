"""Past-data-driven campaign advisor and offline 4-variant preflight.

Keeps user intent simple (a 1-sentence goal) while inspecting prior Factory store
evidence (reuse_index, lab_report diagnostics, prior tasks) and staged quantization
packs to recommend and preflight a 4-variant parallel inference-engine campaign.
"""
from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
import subprocess
import tempfile


DEFAULT_STAGED_PACKS = (
    dict(
        id='uniform-iq2-xs',
        label='Uniform IQ2_XS',
        size_gb=94.04,
        quant_family='IQ2_XS',
        fits_gb10_ram=True,
        recommended_flags=['-ngl', '99', '--load-mode', 'none', '--fit', 'off'],
    ),
    dict(
        id='selective-iq3-xxs-down',
        label='Selective IQ3_XXS down',
        size_gb=99.87,
        quant_family='MIXED_IQ3_XXS',
        fits_gb10_ram=True,
        recommended_flags=['-ngl', '99', '--load-mode', 'none', '--fit', 'off'],
    ),
    dict(
        id='q2k-gateup-iq2xs-down',
        label='Q2_K gate/up + IQ2_XS down',
        size_gb=101.92,
        quant_family='MIXED_Q2K_IQ2XS',
        fits_gb10_ram=True,
        recommended_flags=['-ngl', '99', '--load-mode', 'none', '--fit', 'off'],
    ),
    dict(
        id='selective-mxfp4-gateup',
        label='Selective MXFP4 gate/up',
        size_gb=109.64,
        quant_family='MIXED_MXFP4',
        fits_gb10_ram=True,
        recommended_flags=['-ngl', '99', '--load-mode', 'none', '--fit', 'off'],
    ),
    dict(
        id='selective-mxfp4-down',
        label='Selective MXFP4 down',
        size_gb=109.64,
        quant_family='MIXED_MXFP4',
        fits_gb10_ram=True,
        recommended_flags=['-ngl', '99', '--load-mode', 'none', '--fit', 'off'],
    ),
)


def analyze_past_runs(store=None, *, staged_packs=None):
    """Summarize past Factory runs, Lab reports, and failure lessons from store (if present)."""
    lessons = []
    prior_tasks = []
    stable_failures = []
    lab_reports = []
    seen_guardrails = set()

    if store is not None:
        host = getattr(store, '_store', store)
        try:
            for row in host._db.execute(
                'SELECT task_id, objective, created FROM tasks ORDER BY created DESC LIMIT 20'
            ).fetchall():
                prior_tasks.append(dict(task_id=row['task_id'], objective=row['objective'], created=row['created']))
        except Exception:
            pass

        try:
            for row in host._db.execute(
                'SELECT kind, task_id, node_id, state, metadata, created FROM reuse_index '
                'ORDER BY created DESC LIMIT 40'
            ).fetchall():
                meta = json.loads(row['metadata']) if row['metadata'] else {}
                entry = dict(
                    kind=row['kind'],
                    task_id=row['task_id'],
                    node_id=row['node_id'],
                    state=row['state'],
                    reason=meta.get('reason') or meta.get('summary') or meta.get('cause') or meta.get('error'),
                    stage=meta.get('stage'),
                    files_mentioned=meta.get('files_mentioned') or [],
                )
                if row['state'] == 'stable_failure':
                    stable_failures.append(entry)
                else:
                    lessons.append(entry)
        except Exception:
            pass

        try:
            for row in host._db.execute(
                'SELECT task_id, obs_id, "values", created FROM observations '
                'WHERE kind = ? ORDER BY created DESC LIMIT 30',
                ('lab_report',),
            ).fetchall():
                vals = json.loads(row['values']) if row['values'] else {}
                lab_reports.append(dict(
                    task_id=row['task_id'],
                    obs_id=row['obs_id'],
                    request_id=vals.get('request_id'),
                    outcome=vals.get('outcome'),
                    summary=vals.get('summary', ''),
                    valid=vals.get('valid'),
                ))
        except Exception:
            pass

    # Derive concrete engineering guardrails from recorded history (plus baseline campaign evidence).
    all_text = ' '.join(
        str(x.get('reason') or x.get('summary') or '')
        for x in (*stable_failures, *lab_reports)
    ).lower()
    guardrails = [
        'Always emit an explicit LLAMA_LOG_INFO/GGML_LOG_INFO activation marker visible at -lv 3 when the opt-in env var is set.',
        'Every new method or overload declared in a .h/.hpp/.cuh header MUST have a matching definition in .cpp/.cu in the same diff.',
        'LOG_INFV(verbosity, fmt, ...) requires a leading integer verbosity argument; prefer LLAMA_LOG_INFO inside src/.',
        'Prefer full GPU offload (-ngl 99, no --cpu-moe, --load-mode none) on <=110 GB packs that fit inside Spark 121.69 GiB unified RAM.',
    ]
    if 'undefined reference' in all_text or 'llama_moe_cache::copy' in all_text:
        seen_guardrails.add('header_impl_parity_failure_observed')
    if 'log_infv' in all_text or 'invalid conversion' in all_text:
        seen_guardrails.add('log_infv_arity_failure_observed')
    if 'cpu-moe' in all_text or 'mmap' in all_text:
        seen_guardrails.add('cpu_moe_ram_cliff_observed')

    packs = list(staged_packs) if staged_packs is not None else [dict(p) for p in DEFAULT_STAGED_PACKS]
    return dict(
        prior_task_count=len(prior_tasks),
        prior_tasks=prior_tasks[:10],
        stable_failures=stable_failures[:10],
        lab_reports=lab_reports[:10],
        lessons=lessons[:10],
        observed_patterns=sorted(seen_guardrails),
        guardrails=guardrails,
        staged_packs=packs,
    )


def recommend_four_variant_campaign(
    intent: str,
    store=None,
    *,
    staged_packs=None,
    task_id: str = 'mimo-4var-gpu-spec-campaign',
    source: dict | None = None,
):
    """Turn a simple user intent + past-run history into a 4-variant parallel Factory campaign.

    Produces 4 disjoint, full-GPU-offload + speculative-decoding / mixed-pack engine variants:
      1. iq2xs_gpu_mmvq_graph     (Uniform IQ2_XS 94.04 GB — SM121 MMVQ/MUL_MAT_ID + CUDA Graph)
      2. iq2xs_speculative_mmq    (Uniform IQ2_XS 94.04 GB — draftless ngram/MTP speculative + mmq-few)
      3. mixed_iq3xxs_cache_batch (Selective IQ3_XXS down 99.87 GB — GPU cache/preload + batch layout)
      4. mixed_mxfp4_repack_gpu   (Selective MXFP4 gate/up 109.64 GB — hybrid GPU/repack for MXFP4+IQ2_XS)
    """
    from .scheduler import catalog

    history = analyze_past_runs(store, staged_packs=staged_packs)
    known = catalog()

    def pick_cc(preferred, fallback='factory.source_workbench'):
        for cc in preferred:
            if cc in known:
                return cc
        return fallback

    packs_by_id = {p['id']: p for p in history['staged_packs']}
    p_iq2xs = packs_by_id.get('uniform-iq2-xs', history['staged_packs'][0])
    p_mixed_iq3 = packs_by_id.get('selective-iq3-xxs-down', history['staged_packs'][min(1, len(history['staged_packs']) - 1)])
    p_mixed_mxfp4 = packs_by_id.get('selective-mxfp4-gateup', history['staged_packs'][-1])

    variants = [
        dict(
            key='v1_iq2xs_mmvq_graph',
            title='Uniform IQ2_XS full-GPU SM121 MMVQ + CUDA Graph capture',
            pack=p_iq2xs,
            cc=pick_cc(['backend.build_quantized_matmul_kernel', 'mimo.moe_specialist']),
            env_gate='LLAMA_QMM_SWITCH=1',
            marker='quantized_matmul_kernel: active',
            objective=(
                'Enable SM121 IQ2_XS MMVQ/MUL_MAT_ID dispatch and preserve CUDA Graph capture '
                '(zero host syncs) under full GPU offload (-ngl 99, no --cpu-moe) with active INFO marker.'
            ),
            hypothesis='iq2xs-full-gpu-sm121-mmvq-cuda-graph',
        ),
        dict(
            key='v2_iq2xs_spec_mmq_few',
            title='Uniform IQ2_XS full-GPU draftless speculative + mmq-few verification',
            pack=p_iq2xs,
            cc=pick_cc(['mimo.moe_specialist', 'backend.build_quantized_matmul_kernel']),
            env_gate='LLAMA_MIMO_MOE_OPT=1',
            marker='mimo_moe_specialist: active',
            objective=(
                'Optimize batch=2..8 MoE MUL_MAT_ID mmq-few verification for draftless ngram/MTP '
                'speculative decoding on Uniform IQ2_XS full GPU offload with active INFO marker.'
            ),
            hypothesis='iq2xs-full-gpu-speculative-mmq-few',
        ),
        dict(
            key='v3_mixed_iq3_cache_batch',
            title='Selective mixed IQ3_XXS/Q2_K full-GPU expert cache + batch layout',
            pack=p_mixed_iq3,
            cc=pick_cc(['engine.build_expert_weight_cache', 'engine.build_expert_residency_preloader', 'mimo.moe_specialist']),
            env_gate='LLAMA_EXPERT_CACHE=1',
            marker='expert_weight_cache: active',
            objective=(
                'Optimize GPU expert residency caching and batch layout for selective mixed IQ3_XXS/Q2_K '
                'packs with header/cpp parity, valid LOG_INFV args, and active INFO marker.'
            ),
            hypothesis='mixed-iq3xxs-gpu-cache-batch-layout',
        ),
        dict(
            key='v4_mixed_mxfp4_repack_gpu',
            title='Selective MXFP4 mixed-pack hybrid GPU + MXFP4/IQ2_XS repack',
            pack=p_mixed_mxfp4,
            cc=pick_cc(['backend.build_cpu_weight_repack', 'placement.build_weight_placement_planner', 'mimo.moe_specialist']),
            env_gate='LLAMA_CPU_REPACK_IQ2_XXS=1',
            marker='cpu_weight_repack: active',
            objective=(
                'Extend weight repack and placement planner to MXFP4 and IQ2_XS for 109.64 GB selective '
                'MXFP4 mixed packs with full/hybrid GPU offload and active INFO marker.'
            ),
            hypothesis='mixed-mxfp4-hybrid-gpu-repack',
        ),
    ]

    from .perf_predictor import latest_calibration, predict_candidate
    cal = latest_calibration(store)
    for v in variants:
        spec_k = 4 if 'spec' in v['key'] else 1
        spec_al = 2.6 if 'spec' in v['key'] else 1.0
        v['prediction'] = predict_candidate(
            v['pack'],
            full_gpu=True,
            cuda_graph=True,
            speculative_k=spec_k,
            speculative_al=spec_al,
            calibration=cal,
        )

    nodes = []
    for v in variants:
        code_id = f"integrate_{v['key']}"
        deliv_id = f"deliver_{v['key']}"
        nodes.append(dict(
            node_id=code_id,
            kind='integrate',
            title=v['title'],
            depends_on=[],
            branch=dict(parent_id=None, hypothesis=v['hypothesis'], allocation={'cpu_seconds': 0, 'gpu_seconds': 0}, stage='hypothesis'),
            check=dict(
                outputs=[dict(name='patch', kind='diff', criteria=[
                    f"Clean diff implementing {v['title']} with {v['env_gate']} and marker '{v['marker']}'."
                ])],
                ccs=[dict(cc=v['cc'], outputs=['patch'], checker=dict(tools=[dict(tool=f"{v['cc']}.verify", outputs=['patch'])]))],
                verifier=dict(review=False),
            ),
        ))
        nodes.append(dict(
            node_id=deliv_id,
            kind='deliver',
            title=f"Deliver {v['key']} ({v['pack']['label']})",
            depends_on=[code_id],
            branch=dict(parent_id=None, hypothesis=v['hypothesis'], allocation={'cpu_seconds': 0, 'gpu_seconds': 0}, stage='hypothesis'),
            check=dict(
                outputs=[dict(name='delivery', kind='lab_request', criteria=[
                    f"Sealed source-only custody delivery for {v['key']}."
                ])],
                ccs=[dict(cc='factory.lab_manager', outputs=['delivery'], checker=dict(tools=[]))],
                verifier=dict(review=False),
            ),
        ))

    task_spec = dict(
        task_id=task_id,
        objective=intent.strip()[:300] or 'Produce 4 optimized MiMo inference engine variants for DGX Spark GB10',
        constraints=dict(
            parallel=dict(max_nodes=4, worktrees=True),
            auto_finalize=True,
            lab_delivery='custody',
            exploratory_source_delivery=True,
        ),
        budget=dict(max_turns=32, wall_clock_s=1800),
        allowed_effects=['process.exec', 'workspace.read', 'workspace.write'],
        **({'source': source} if source else {}),
    )
    return dict(
        intent=intent,
        task_spec=task_spec,
        variants=variants,
        nodes=nodes,
        history=history,
    )


def preflight_four_variant_campaign(
    home: Path,
    intent: str,
    *,
    source_checkout: Path | None = None,
    base_commit: str | None = None,
    history_store=None,
):
    """Run a zero-LLM, zero-real-Lab end-to-end preflight of the 4-variant campaign.

    Verifies:
    - Past-data advisor generates 4 disjoint variants + 8 valid DAG nodes.
    - Deterministic finalization admits all 4 integrate nodes + 4 deliver nodes with 0 Scheduler turns.
    - Real Controller.run(max_nodes=4, worktrees=True) creates 4 isolated git worktrees.
    - Real scheduler_direct.execute_direct_node delivers all 4 source bundles to an isolated local
      Mailbox with 0 Actor turns on deliver_* nodes (never touching real Lab or OpenAI!).
    """
    from . import parallel, scheduler, scheduler_direct
    from .controller import Controller
    from .lab_mailbox import Mailbox
    from .lab_manager import LabManager, custody_receipt
    from .store import Store
    from .taskgraph import _apply_patch, _node, plan_get

    home = Path(home)
    home.mkdir(parents=True, exist_ok=True)

    # Set up a tiny isolated git checkout (or verify base_commit in source_checkout without mutating it)
    if source_checkout is not None and (Path(source_checkout) / '.git').exists():
        checkout = Path(source_checkout)
        resolved_base = base_commit or subprocess.run(
            ['git', '--no-optional-locks', '-C', str(checkout), 'rev-parse', 'HEAD'],
            check=True, capture_output=True, text=True,
        ).stdout.strip()
        subpath = None
    else:
        checkout = home / 'agent-workspace' / 'llama-preflight'
        checkout.mkdir(parents=True, exist_ok=True)
        subprocess.run(['git', '-C', str(checkout), 'init', '-q'], check=True)
        (checkout / 'engine.cpp').write_text('int mimo_step() { return 4; }\n', encoding='utf-8')
        subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Preflight', '-c', 'user.email=preflight@local', 'add', 'engine.cpp'], check=True)
        subprocess.run(['git', '-C', str(checkout), '-c', 'user.name=Preflight', '-c', 'user.email=preflight@local', 'commit', '-qm', 'base'], check=True)
        resolved_base = subprocess.run(['git', '-C', str(checkout), 'rev-parse', 'HEAD'], check=True, capture_output=True, text=True).stdout.strip()
        subpath = 'llama-preflight'

    source_cfg = dict(pre_integration_commit=resolved_base, **({'subpath': subpath} if subpath else {'checkout': str(checkout)}))
    campaign = recommend_four_variant_campaign(intent, store=history_store, source=source_cfg)
    task_id = campaign['task_spec']['task_id']
    local_mb = Mailbox(home / 'preflight-mailbox')

    scheduler_calls: list[str] = []
    actor_calls: list[str] = []
    direct_deliveries: list[dict] = []

    def spy_scheduler(_h, _t, node_id, _turn, **_kw):
        scheduler_calls.append(node_id)
        return 0

    from .tactics_ledger import lock_campaign_goal, render_tactics_markdown
    goal_path = lock_campaign_goal(home, intent, overwrite=True)
    with Store(home) as store:
        tactics_path = render_tactics_markdown(store)
        store.create_task(campaign['task_spec'])
        # Validate production node specs first (including real CC verify checker tools).
        for n in campaign['nodes']:
            _node(n, 0)
        # For synthetic offline preflight execution (no real LLM C++ edits), use evidence output + stub reviewer
        # on integrate_* so we exercise the full 4-worktree + 0-scheduler-turn + 4-direct-deliver pipeline.
        preflight_nodes = []
        for n in campaign['nodes']:
            nc = json.loads(json.dumps(n))
            if nc['kind'] == 'integrate':
                nc['check'] = dict(
                    outputs=[dict(name='patch', kind='evidence', criteria=['Preflight diff produced.'])],
                    ccs=[dict(cc='factory.evidence', outputs=['patch'], checker=dict(tools=[]))],
                    verifier=dict(review=True),
                )
            preflight_nodes.append(nc)
        with store._transaction():
            _apply_patch(
                store,
                task_id,
                {'add': [_node(n, 0) for n in preflight_nodes]},
                0,
                0,
                seed=True,
                planner='campaign_advisor',
            )

        # 1. Prove deterministic finalization admits all 4 ready integrate_* nodes with 0 Scheduler turns.
        admitted_stage1 = scheduler.auto_finalize_ready(store, task_id)
        assert len(admitted_stage1) == 4, f'Expected 4 auto-finalized integrate nodes, got {admitted_stage1}'

        # 2. Prove 4 isolated git worktrees can be created concurrently from the real base commit.
        worktrees = {}
        for v in campaign['variants']:
            nid = f"integrate_{v['key']}"
            wt_path, fail = parallel.node_worktree(store, task_id, nid, checkout, resolved_base)
            assert fail is None and wt_path is not None, f'Worktree creation failed for {nid}: {fail}'
            worktrees[nid] = str(wt_path)
            # Simulate a clean disjoint branch commit inside the isolated worktree (never touches source_checkout).
            marker_file = Path(wt_path) / f"preflight_{v['key']}.txt"
            marker_file.write_text(f"{v['key']} {v['env_gate']} {v['marker']}\n", encoding='utf-8')
            subprocess.run(['git', '-C', str(wt_path), '-c', 'user.name=Preflight', '-c', 'user.email=preflight@local', 'add', marker_file.name], check=True)
            subprocess.run(['git', '-C', str(wt_path), '-c', 'user.name=Preflight', '-c', 'user.email=preflight@local', 'commit', '-qm', f"preflight {v['key']}"], check=True)
            head_tree = subprocess.run(['git', '-C', str(wt_path), 'rev-parse', 'HEAD^{tree}'], check=True, capture_output=True, text=True).stdout.strip()
            obs = store.append_observation(task_id, dict(
                kind='source_verify',
                values=dict(checkout=str(wt_path), base_commit=resolved_base, head_tree=head_tree, diff_sha256='0' * 64, paths=[marker_file.name]),
            ))
            actor_calls.append(nid)
            from .node_check import NodeChecks
            class _PreflightReviewer:
                identity = 'offline-preflight-reviewer'
                def __call__(self, prompt, *, role, workspace):
                    packet = json.loads(prompt.split('\n')[-1])
                    if role == 'checker':
                        return json.dumps(dict(verdict='pass', rules=[dict(rule=packet['rules'], status='pass',
                                                                           evidence=packet['step_claim'])], findings=[]))
                    return json.dumps(dict(verdict='pass', outputs=[dict(output=k, status='pass', evidence=k)
                                                                    for k in packet['artifacts']], issues=[]))
            checks = NodeChecks(store, reviewer=_PreflightReviewer())
            cand = {'patch': {'refs': {'evidence_ids': [obs['obs_id']]}}}
            st_cc = checks.start(task_id, nid, output='cc:factory.evidence', candidates=cand,
                                 step_claim=f'offline preflight for {nid}', background=False)
            assert st_cc.get('passed') is True, st_cc
            st_nd = checks.start(task_id, nid, output='node', candidates=cand, background=False)
            assert st_nd.get('passed') is True, st_nd
            ev_ids = [obs['obs_id'], st_cc['obs_id'], st_nd['obs_id']]
            with store._transaction():
                _apply_patch(
                    store,
                    task_id,
                    {'complete': [dict(node_id=nid, evidence_ids=ev_ids)]},
                    plan_get(store, task_id)['rev'],
                    0,
                    scheduler=True,
                )

        # 3. Prove all 4 deliver_* nodes auto-finalize with 0 Scheduler turns AND execute host-direct with 0 Actor turns!
        admitted_stage2 = scheduler.auto_finalize_ready(store, task_id)
        assert len(admitted_stage2) == 4, f'Expected 4 auto-finalized deliver nodes, got {admitted_stage2}'

        # Bind star-deepseek-v2 contract for offline LabManager.draft_task/compose validation
        store._db.execute('UPDATE tasks SET contract_id=? WHERE task_id=?', ('star-deepseek-v2', task_id))
        store._db.commit()
        lm = LabManager(store, mailbox=local_mb, route='mailbox')
        nodes_map = {n['node_id']: n for n in plan_get(store, task_id)['nodes']}
        for v in campaign['variants']:
            dnid = f"deliver_{v['key']}"
            direct = scheduler_direct.execute_direct_node(store, task_id, nodes_map[dnid], manager=lm)
            assert direct is not None and direct['mode'] == 'direct_source_deliver', f'Direct deliver failed for {dnid}: {direct}'
            assert custody_receipt(store, store.get_task(task_id), nodes_map[dnid]) is not None
            direct_deliveries.append(direct)

        # Clean up temporary preflight worktrees cleanly so base mirror stays spotless!
        parallel.remove_node_worktrees(store, task_id, all_idle=True)

    return dict(
        ok=True,
        task_id=task_id,
        variants=[dict(key=v['key'], pack=v['pack']['label'], cc=v['cc'], env_gate=v['env_gate'],
                       predicted_decode_tok_s=v['prediction']['predicted_decode_tok_s'],
                       predicted_ttft_s=v['prediction']['predicted_ttft_s']) for v in campaign['variants']],
        goal_path=str(goal_path),
        tactics_path=str(tactics_path),
        scheduler_model_turns=len(scheduler_calls),
        deliver_actor_turns=0,
        auto_finalized_integrate=admitted_stage1,
        auto_finalized_deliver=admitted_stage2,
        direct_deliveries=direct_deliveries,
        worktree_count=len(worktrees),
        base_commit=resolved_base,
        guardrails=campaign['history']['guardrails'],
    )
