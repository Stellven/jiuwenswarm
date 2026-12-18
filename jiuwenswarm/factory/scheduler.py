"""Scheduler: which planned nodes can run now, with what, and within which limits.

It reads the task graph (from the planner) and the node contracts (from the contract)
and works out the next work. It is deterministic and starts nothing: the agent works
the node, ``jobq`` orders the jobs it submits, and the host enforces what this module
decides:

* a node runs only when every predecessor is done (``taskgraph.dispatch_precondition``);
* a job that names a node is admitted only within the node's ``authority_ceiling`` and
  ``node_limits`` (``admitted``), atomically per node, and a retry with the same
  idempotency key is never charged twice;
* only the contracted deliver node may compose the lab package;
* a node is done only when every required output passed its check (``node_check``).

``next_work`` is what the agent sees at the start of every turn and through
``factory.evidence.plan_next``: for each node that can run, its objective, its inputs
resolved to the passing checks of the nodes that produced them, the outputs it owes with
their criteria and verifiers, the capsules that help, and what is left of its limits.
"""
from __future__ import annotations

from collections.abc import Mapping
from contextlib import contextmanager
import json
import os
import re
import time

from .scheduler_agent import SCHEDULER_ITERATION_EXHAUSTED
from .transport import TRANSIENT_TRANSPORT
from .variant_matrix import infer_dimension_shape, parse_dimension_shape, parse_dimension_spec

LIMIT_KINDS = {'build_attempts': ('build',), 'gpu_launches': ('lab', 'model_run')}
# API capabilities that may name a node: (capsule, capsule capability, attempt kind charged).
NODE_CAPABILITIES = {'builder.submit': ('builder', 'submit', 'build'),
                     'lab.submit': ('lab_client', 'submit', 'lab'),
                     'lab.ab_submit': ('lab_client', 'ab_submit', 'lab'),
                     'lab_manager.compose': ('lab_manager', 'compose', None),
                     # charged per recipe inside capped_run.dispatch (build_attempts or gpu_launches)
                     'capped_runner.start': ('capped_runner', 'start', None)}
WORKSPACE_EFFECTS = {'none': set(), 'read': {'workspace.read'}, 'write': {'workspace.read', 'workspace.write'}}


FINAL_KIND, REFUSAL_KIND = 'node_contract_final', 'node_contract_refusal'
EXTRA_CAPSULES_KIND = 'scheduler_extra_capsules'
# Host records of the scheduler (written with host_run; an agent cannot write host_run, so readers require it):
TURN_KIND, TURN_END_KIND = 'scheduler_turn', 'scheduler_turn_outcome'
MISSING_FINAL_REASON = 'scheduler finished successfully without recording a final'
# One bounded outcome per scheduler turn (scheduler_turn_outcome.values.outcome).
TURN_OUTCOMES = ('admitted', 'revised', 'cc_requested', 'replan_requested', 'ended', 'refused', 'malformed',
                 'owner_decision_needed', 'stale', 'no_proposal', 'timeout', 'transport_error', 'interrupted',
                 'unavailable', 'host_error', 'missing_final', TRANSIENT_TRANSPORT, SCHEDULER_ITERATION_EXHAUSTED)
TURN_MODES = ('finalize', 'revise')  # finalize: the first final; revise: after a failed check (scheduler_actions)
DECISION_STARTS = {'capsule_check.start', 'node_verifier.start', 'node_check.start'}


class ContractUnavailable(ValueError):
    """A task with node contracts whose contracts cannot be read or are invalid: nothing dispatches."""


def select_prediction(snapshot, registry, *, timeout_s=None):
    """Select one untested eligible configuration without dispatching it."""
    from .prediction import choose

    return choose(snapshot, registry, timeout_s=timeout_s)


def open_prediction_campaign(database, snapshot, registry, *, admissions, scope, boundary_number, timeout_s):
    """Freeze the approved policy at a planning boundary and open sequential Scheduler reservations."""
    from .prediction_campaign import PredictionCampaign

    return PredictionCampaign(
        database, snapshot, registry, admissions=admissions, scope=scope, boundary_number=boundary_number,
        timeout_s=timeout_s, selector=select_prediction,
    )


_DATA_AXIS_PARTS = frozenset({
    'weight-pack-compiler', 'prefix-reuse', 'residency-policy', 'expert-cache',
    'positional-state-store', 'placement', 'kv-cache', 'quantization', 'memory-planning',
})


def _fixed_axes_from_contract(task_input) -> dict[str, int] | None:
    """Derive locked wave axes (such as D=1 when weights/KV stay fixed) from an intent.contract/2."""
    if not isinstance(task_input, Mapping):
        return None
    from . import requirements as req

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
            or (changed_names & _DATA_AXIS_PARTS)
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


def _infer_auto_deliveries(constraints, *, task_input=None, deliveries=None) -> int:
    if type(deliveries) is int and 1 <= deliveries <= 4096:
        return deliveries
    if isinstance(constraints, Mapping):
        for key in ('deliveries_per_run', 'deliveries'):
            val = constraints.get(key)
            if type(val) is int and 1 <= val <= 4096:
                return val
        deliv = constraints.get('delivery')
        if isinstance(deliv, Mapping):
            for key in ('max_deliveries', 'min_deliveries'):
                val = deliv.get(key)
                if type(val) is int and 1 <= val <= 4096:
                    return val
    if isinstance(task_input, Mapping):
        from . import requirements as req

        dinfo = req.delivery_info(task_input)
        if dinfo.get('declared'):
            val = dinfo.get('max_deliveries') or dinfo.get('min_deliveries')
            if type(val) is int and 1 <= val <= 4096:
                return val
    return 16


def matrix_wave_options(
    constraints,
    *,
    deliveries: int | None = None,
    fixed_axes=None,
    available_slot_counts=None,
    task_input=None,
):
    """Read optional wave settings from intent or task execution constraints."""
    options = {}
    if not isinstance(constraints, Mapping):
        return options
    if 'dimension_shape' in constraints:
        raw_shape = constraints['dimension_shape']
        if raw_shape is None:
            raise ValueError('dimension_shape must be "auto", an N-axis string, or a mapping; got NoneType')
        spec = parse_dimension_spec(raw_shape)
        if spec.is_auto:
            eff_deliveries = _infer_auto_deliveries(constraints, task_input=task_input, deliveries=deliveries)
            eff_fixed = fixed_axes
            if eff_fixed is None:
                eff_fixed = constraints.get('fixed_axes')
            if eff_fixed is None and task_input is not None:
                eff_fixed = _fixed_axes_from_contract(task_input)
            options['dimension_shape'] = infer_dimension_shape(
                eff_deliveries,
                fixed_axes=eff_fixed,
                available_slot_counts=available_slot_counts,
            )
        else:
            options['dimension_shape'] = dict(spec.axes)
    if 'parent_winner' in constraints:
        parent = constraints['parent_winner']
        if not isinstance(parent, Mapping) or any(
            not isinstance(slot, str) or not slot or not isinstance(choice, str) or not choice
            for slot, choice in parent.items()
        ):
            raise ValueError('parent_winner must map slot names to option names')
        options['parent_winner'] = dict(parent)
    return options


def plan_matrix_batch(slots, *, task=None, dimension_shape=None, parent_winner=None, quality_parent_identity=None,
                      max_combos=None, tactics_store=None, measured_main_effects=None,
                      phase='auto', predictor=None, rsi_predictor=None,
                      ranking_mode='per_dimension', include_stock_control=None,
                      target_profile=None, telemetry_out=None, ir_recorder=None,
                      kernel_profile=None, kernel_profile_path=None,
                      cc_scorecard=None, active_lane_cap=None,
                      model_fully_resident=None, screened_out=None, screening_context=None,
                      additional_negative_rules=(), matrix_prediction=None):
    """Plan sealed options, optionally pruning choices from an authenticated Lab screening receipt.

    The host supplies the campaign's screened_out rows and the source base,
    pack manifest digest and target profile of the next wave explicitly.
    """
    from . import rsi_predictor_bridge, tactics_ledger, variant_matrix

    if matrix_prediction is not None:
        ranking_mode = 'post_cartesian'
    task = task or {}
    constraints = task.get('execution_constraints', task.get('constraints', task))
    wave = matrix_wave_options(constraints, deliveries=max_combos)
    if (
        dimension_shape is None
        and isinstance(constraints, Mapping)
        and 'dimension_shape' in constraints
        and constraints['dimension_shape'] is not None
        and parse_dimension_spec(constraints['dimension_shape']).is_auto
        and not constraints.get('fixed_axes')
    ):
        wave['dimension_shape'] = 'auto'
        if max_combos is None:
            deliv = constraints.get('delivery')
            if isinstance(deliv, Mapping):
                val = deliv.get('max_deliveries') or deliv.get('min_deliveries')
                if type(val) is int and 1 <= val <= 4096:
                    max_combos = val
    if model_fully_resident is None and isinstance(constraints, Mapping):
        model_fully_resident = constraints.get('model_fully_resident')
    if dimension_shape is not None:
        wave['dimension_shape'] = dimension_shape
    resolved_target = target_profile or (constraints.get('target_profile') if isinstance(constraints, Mapping) else None)
    bindings = None
    if kernel_profile is not None or kernel_profile_path is not None:
        from .profile_measurements import load_profile, read_path
        from .profile_bindings import catalog_bindings
        from .scheduler_brief import ccs_root

        if kernel_profile_path is not None:
            if kernel_profile is not None:
                raise ValueError('Supply kernel_profile or kernel_profile_path')
            kernel_profile, kernel_profile_path = read_path(kernel_profile_path), None
        measurement = load_profile(kernel_profile)
        reported_target = (measurement or {}).get('provenance', {}).get('target_profile')
        if reported_target and resolved_target and reported_target != resolved_target:
            raise ValueError('Kernel profile targets a different wave profile')
        resolved_target = resolved_target or reported_target
        bindings = catalog_bindings(ccs_root())
    if screening_context is not None and resolved_target is not None:
        screening_context = {**screening_context, 'target_profile': resolved_target}
    model_id = constraints.get('model_id') if isinstance(constraints, Mapping) else None
    quality_lookup = dict(target_profile=resolved_target, model_id=model_id, slots=slots,
                          expected_quality_identity=quality_parent_identity)
    resolved = None
    if parent_winner in ('latest', 'previous_best', 'auto'):
        resolved = rsi_predictor_bridge.resolve_previous_best(tactics_store, **quality_lookup)
        if resolved:
            wave['parent_winner'] = resolved
    elif parent_winner is not None:
        wave['parent_winner'] = parent_winner

    fixed_controls = None
    if active_lane_cap is None and isinstance(constraints, Mapping):
        active_lane_cap = constraints.get('active_lane_cap')
    if cc_scorecard is not None or active_lane_cap is not None:
        from dataclasses import replace
        from .cc_scorecard import DEFAULT_CAP, FORMAT, certified_receipts, compute_scorecard
        from .plan_catalog import bound_active_lanes

        variant_matrix.validate_slot_disjointness(slots)
        slots = variant_matrix._eligible_slots(
            slots, model_fully_resident, dimensional=bool(wave or rsi_predictor is not None
                                                         or ranking_mode == 'post_cartesian'),
            screened_out=screened_out, screening_context=screening_context,
        )
        scorecard = cc_scorecard if cc_scorecard is not None else {'schema': FORMAT, 'capsules': {}}
        if cc_scorecard is not None and scorecard['target_profile'] != resolved_target:
            raise ValueError('CC lifecycle scorecard targets a different wave profile')
        parent = wave.get('parent_winner') or {}
        releases = {(slot.cc_id or slot.name, slot.cc_release or ''): slot.cc_release for slot in slots
                    if any(option.name != 'stock' for option in slot.options)}
        if cc_scorecard is None and tactics_store is not None and resolved_target:
            host = getattr(tactics_store, '_store', tactics_store)
            observed = certified_receipts(host, resolved_target)
            scores = {}
            for (cc, _), release in releases.items():
                if release:
                    score = compute_scorecard(observed, releases={cc: release}, target_profile=resolved_target)
                    scores.update(score['capsules'])
            scorecard = dict(scorecard, capsules=scores)
        cap = DEFAULT_CAP if active_lane_cap is None else active_lane_cap
        selected_ccs = bound_active_lanes(releases, scorecard, cap=cap)
        ranked = {cc: rank for rank, cc in enumerate(selected_ccs)}
        def identity(slot):
            return slot.cc_id or slot.name, slot.cc_release or ''

        eligible = sorted((slot for slot in slots if identity(slot) in ranked),
                          key=lambda slot: (ranked[identity(slot)], slot.name))
        admitted = set()
        for slot in eligible:
            for option in slot.options:
                if len(admitted) < cap and option.name not in ('stock', parent.get(slot.name)):
                    admitted.add((slot.name, option.name))
        slots = [replace(slot, options=tuple(option for option in slot.options
                 if option.name in ('stock', parent.get(slot.name)) or (slot.name, option.name) in admitted))
                 for slot in slots]
        varying = {name for name, _ in admitted}
        fixed_controls = set(parent) - varying
        controls = 2 if parent and include_stock_control else 1
        max_combos = cap + controls if max_combos is None else min(max_combos, cap + controls)

    if wave or rsi_predictor is not None or ranking_mode == 'post_cartesian':
        tactic_history = None
        if ranking_mode == 'post_cartesian':
            tactic_history = tactics_ledger.list_tactics(tactics_store, limit=None)
        if predictor is None and rsi_predictor is not None:
            prof = resolved_target or 'bluezone-sm89'
            if tactic_history is not None:
                history = [row for row in tactic_history
                           if row.get('target_profile') in (None, prof) and row.get('model_id') in (None, model_id)][:20]
            else:
                history = tactics_ledger.list_tactics(tactics_store) if tactics_store is not None else ()
            predictor = lambda combo: rsi_predictor.score(combo, target_profile=prof, history=history).predicted_tok_s
        elif predictor is None and measured_main_effects:
            def measured_rank(combo):
                return sum(variant_matrix._score(measured_main_effects.get(choice, {}))
                           for choice in combo.choices.items())

            predictor = measured_rank
        # Default carryover policy (Run 5.2+): when parent_winner is set, spend 100% of N on new candidates + anchor.
        inc_stock = (wave.get('parent_winner') is None) if include_stock_control is None else bool(include_stock_control)
        telem = telemetry_out if telemetry_out is not None else {}
        selected = variant_matrix.plan_dimensional_wave(
            slots, **wave, max_combos=max_combos, predictor=predictor,
            tactics_ledger=(*(tactics_ledger.matrix_negative_rules(tactics_store) if tactic_history is None else ()),
                            *additional_negative_rules),
            tactic_history=tactic_history,
            ranking_mode=ranking_mode, include_stock_control=inc_stock, fixed_controls=fixed_controls,
            telemetry_out=telem, kernel_profile=kernel_profile, profile_bindings=bindings, release_store=tactics_store,
            model_fully_resident=model_fully_resident, screened_out=screened_out,
            screening_context=screening_context, target_profile=resolved_target,
            quality_authority=(tactics_store, quality_parent_identity, model_id),
            base_commit=(task.get('source') or {}).get('pre_integration_commit'),
            matrix_prediction=matrix_prediction,
        )
        if ir_recorder is not None:
            ir_recorder.record_step(
                "C x D x R Dimensional Slot Mixing & Pruning",
                summary=f"Selected {len(selected)} deliveries via {ranking_mode} ({telem.get('pruned_count', 0)} pruned).",
                slot_mixing={
                    "compute_pool": [o.name for s in slots if (s.dimension or '').upper() == 'C' for o in s.options],
                    "data_pool": [o.name for s in slots if (s.dimension or '').upper() == 'D' for o in s.options],
                    "runtime_pool": [o.name for s in slots if (s.dimension or '').upper() == 'R' for o in s.options],
                    "raw_cartesian_count": telem.get("raw_cartesian_count", len(selected)),
                    "pruned_count": telem.get("pruned_count", 0),
                    "surviving_count": len(selected),
                },
                ir_excerpt=telem,
            )
        return selected

    return variant_matrix.plan_exploration_batch(
        slots, tactics_store=tactics_store, measured_main_effects=measured_main_effects,
        max_combos=16 if max_combos is None else max_combos, phase=phase,
        kernel_profile=kernel_profile, profile_bindings=bindings,
        model_fully_resident=model_fully_resident, screened_out=screened_out, screening_context=screening_context,
    )


def engine_recipe_choices(recipe):
    """Translate an executable engine recipe into its stable C/R slot choices."""
    from .release import digest_of

    if (not isinstance(recipe, dict) or recipe.keys() != {'flash_attention', 'speculation'}
            or type(recipe['flash_attention']) is not bool):
        raise ValueError('Invalid engine recipe')
    speculation = recipe['speculation']
    if speculation is not None and (
        not isinstance(speculation, dict) or speculation.keys() - {'tuning'} != {'mode', 'batch', 'lookup', 'exact'}
        or not isinstance(speculation['mode'], str)
        or speculation['mode'] not in {'ngram-mod', 'ngram-simple', 'ngram-map-k'}
        or type(speculation['batch']) is not int or not 2 <= speculation['batch'] <= 8
        or type(speculation['lookup']) is not int or not 1 <= speculation['lookup'] <= 32
        or type(speculation['exact']) is not bool
    ):
        raise ValueError('Invalid speculative decoding recipe')
    if speculation is not None and 'tuning' in speculation:
        from .engine_generation import check
        check(speculation)
    return {'flash_attention': 'on' if recipe['flash_attention'] else 'off',
            'speculation': 'disabled' if speculation is None else digest_of(speculation)}


def engine_experiment_admission_binding(request):
    """Return the immutable inputs a Scheduler admission must acknowledge."""
    from .release import digest_of

    decision = request.get('cross_run_decision')
    required = {
        'wave', 'parent_recipe', 'parent_report_sha256', 'execution_constraints', 'excluded_recipes', 'strategy',
    }
    if (not isinstance(decision, dict) or decision.keys() not in (required, required | {'source'}, required | {'prediction'})
            or type(decision['wave']) is not int or not 1 <= decision['wave'] <= 2**53 - 1
            or not isinstance(decision['strategy'], str) or not decision['strategy'].strip()
            or not isinstance(decision['excluded_recipes'], list)
            or not isinstance(decision['parent_report_sha256'], str)
            or not re.fullmatch(r'[a-f0-9]{64}', decision['parent_report_sha256'])):
        raise ValueError('Invalid engine cross-run decision or parent report')
    parent = engine_recipe_choices(decision['parent_recipe'])
    candidate = engine_recipe_choices(request['recipe'])
    if 'prediction' in decision:
        prediction = decision['prediction']
        if (not isinstance(prediction, dict)
                or prediction.keys() != {'request_id', 'decision_digest', 'snapshot_digest', 'policy'}
                or not isinstance(prediction['request_id'], str) or not prediction['request_id'].strip()
                or any(not isinstance(prediction[key], str) or not re.fullmatch(r'[a-f0-9]{64}', prediction[key])
                       for key in ('decision_digest', 'snapshot_digest'))
                or not isinstance(prediction['policy'], dict) or prediction['policy'].keys() != {'method', 'revision'}):
            raise ValueError('Prediction decision must identify its reserved snapshot and approved revision')
        from .prediction import PolicyPin
        PolicyPin(**prediction['policy'])
    if 'source' in decision:
        source = decision['source']
        if (not isinstance(source, dict) or source.keys() != {
                'parent_head_tree', 'head_tree', 'cc_sha256', 'bundle_sha256'}
                or any(not isinstance(value, str) or not re.fullmatch(
                    r'[0-9a-f]{40}' if key.endswith('tree') else r'[0-9a-f]{64}', value)
                       for key, value in source.items())
                or source['parent_head_tree'] == source['head_tree'] or candidate != parent
                or decision['strategy'] != 'source-candidate' or decision['excluded_recipes']):
            raise ValueError('A source candidate must isolate one changed tree with fixed runtime settings')
        parent['source_tree'] = source['parent_head_tree']
        candidate['source_tree'] = source['head_tree']
    raw_constraints = decision['execution_constraints']
    constraints = matrix_wave_options(raw_constraints)
    if (not isinstance(raw_constraints, dict) or raw_constraints.keys() != {'parent_winner', 'dimension_shape'}
            or constraints != raw_constraints or constraints['parent_winner'] != parent):
        raise ValueError('Engine decision must pin the exact Scheduler parent_winner and C/D/R shape')
    shape = {'C': 1 + ('source' in decision or candidate['flash_attention'] != parent['flash_attention']), 'D': 1,
             'R': 1 + (candidate['speculation'] != parent['speculation'])}
    if constraints['dimension_shape'] != shape or candidate == parent:
        raise ValueError('Engine recipe must change exactly the declared C/D/R dimensions from its parent')
    excluded = [engine_recipe_choices(recipe) for recipe in decision['excluded_recipes']]
    if candidate in excluded:
        raise ValueError('Engine recipe is excluded by retained case evidence')
    return {
        'job_id': request['job_id'], 'wave': decision['wave'], 'execution_constraints': constraints,
        'parent_report_sha256': decision['parent_report_sha256'], 'recipe': request['recipe'],
        'decision_sha256': digest_of(decision), 'selected': {'parent': parent, 'candidate': candidate},
    }


def admit_engine_experiment(request, *, tactics_store=None):
    """Admit the private Lab's single candidate through the native M2 matrix planner."""
    from .variant_matrix import SlotOption, SlotSpec

    ack = engine_experiment_admission_binding(request)
    parent, candidate = (ack['selected'][key] for key in ('parent', 'candidate'))
    slots = tuple(
        SlotSpec(slot, (), tuple(SlotOption(name) for name in sorted({'stock', parent[slot], candidate[slot]})),
                 dimension=dimension)
        for slot, dimension in (('flash_attention', 'C'), ('speculation', 'R'), ('source_tree', 'C'))
        if slot in parent
    )
    excluded = [engine_recipe_choices(recipe) for recipe in request['cross_run_decision']['excluded_recipes']]
    scoped_rules = [{'matrix_options': choices} for choices in excluded if choices != parent]
    selected = plan_matrix_batch(
        slots, task={'execution_constraints': ack['execution_constraints']},
        max_combos=2, ranking_mode='post_cartesian', include_stock_control=False,
        predictor=lambda combo: int(combo.choices == candidate),
        tactics_store=tactics_store, additional_negative_rules=scoped_rules,
    )
    if [combo.choices for combo in selected] != [parent, candidate]:
        raise ValueError('M2 Scheduler matrix did not admit the exact parent and candidate')
    return ack


def _contracts(host, task):
    """Return None only when the task and its readable plan genuinely have no node contracts."""
    from .node_contract import FORMAT, for_task
    try:
        document = for_task(task) if task.get('contract_id') else None
    except (OSError, ValueError) as exc:
        raise ContractUnavailable(f'The node contracts of task {task["task_id"]} cannot be read or are invalid: '
                                  f'{exc}') from exc
    if document is not None and document.get('format') != FORMAT:
        raise ContractUnavailable('The scheduler requires factory.node-contracts/2. Convert format 1 with '
                                  'scripts/factory/convert_node_contracts.py')
    if document is None and any(n.get('node_contract') for n in _graph(host, task['task_id'])['nodes']):
        raise ContractUnavailable(f'The plan for task {task["task_id"]} names node contracts that its contract lacks')
    return document


def _host_records(host, task_id, kind):
    """(obs_id, values, rowid) of host-written records of one kind, oldest first."""
    rows = host._db.execute('SELECT obs_id, "values", host_run, rowid FROM observations WHERE task_id=? AND kind=? '
                            'ORDER BY rowid', (task_id, kind))
    out = []
    for obs_id, values, host_run, rowid in rows:
        if json.loads(host_run):
            out.append((obs_id, json.loads(values), rowid))
    return out


def host_record(host, task_id, kind, values, *, by, module, limitations, source_artifacts=()):
    """Append a host record (non-empty host_run), also from inside an open store transaction."""
    import uuid
    record = dict(obs_id=uuid.uuid4().hex, task_id=task_id, source_artifacts=list(source_artifacts),
                  kind=kind, values=values, error={},
                  host_run=dict(by=by, module=module), confidence=None, limitations=limitations, created=time.time())
    if host._db.in_transaction:
        host._insert('observations', record)
        return dict(values, obs_id=record['obs_id'])
    row = host.append_observation(task_id, {k: v for k, v in record.items() if k != 'task_id'})
    return dict(row['values'], obs_id=row['obs_id'])


def _last_rowid(host, task_id):
    return host._db.execute('SELECT COALESCE(MAX(rowid), 0) FROM observations WHERE task_id=?', (task_id,)).fetchone()[0]


def _final_binding():
    """The host resolver for admitted finals and dispatch bindings (final_binding.py)."""
    try:
        from . import final_binding
    except ImportError as exc:  # fail closed: a preliminary node never dispatches without the resolver
        raise ValueError('The final-contract binding resolver (final_binding.py) is not installed; '
                         'preliminary nodes do not dispatch') from exc
    return final_binding


def _graph(host, task_id):
    from .taskgraph import plan_get
    return plan_get(host, task_id)


def excused(host, task_id):
    """Attempts an operator recorded as host faults (kind attempt_excused): they do not use the node's limits."""
    rows = host._db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=?', (task_id, 'attempt_excused'))
    return {json.loads(values).get('attempt_id') for (values,) in rows}


def _attempts(host, task_id, node_id):
    skip = excused(host, task_id)
    rows = host._db.execute('SELECT attempt_id, kind, request FROM attempts WHERE task_id=?', (task_id,))
    return [kind for attempt_id, kind, request in rows
            if json.loads(request or '{}').get('node_id') == node_id and attempt_id not in skip]


def excuse(host, task_id, attempt_id, reason):
    """Operator: record that an attempt failed for a host reason (the machine, the recipe, the environment), so it
    does not count against its node's build_attempts or gpu_launches. The attempt and its evidence stay."""
    row = host._db.execute('SELECT kind, state, request FROM attempts WHERE task_id=? AND attempt_id=?',
                           (task_id, attempt_id)).fetchone()
    if not row:
        raise ValueError(f'No attempt {attempt_id} in task {task_id}')
    kind, state, request = row
    if state in {'queued', 'running'}:
        raise ValueError(f'Attempt {attempt_id} is still {state}')
    if not reason.strip():
        raise ValueError('Say why the attempt is a host fault')
    if attempt_id in excused(host, task_id):
        return dict(attempt_id=attempt_id, excused=True, already=True)
    node_id = json.loads(request or '{}').get('node_id')
    host.append_observation(task_id, dict(
        kind='attempt_excused', values=dict(attempt_id=attempt_id, node_id=node_id, kind=kind, state=state, reason=reason),
        host_run=dict(by='operator', module='jiuwenswarm.factory.scheduler'),
        limitations='Operator record: the attempt does not count against the node limits; its evidence is unchanged.'))
    return dict(attempt_id=attempt_id, node_id=node_id, excused=True)


def operator_inputs(host, task_id, text_chars=600):
    """The run's operator_input records: key, path, sha256, how it was made and its stated results."""
    out = {}
    for (values,) in host._db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=? ORDER BY created, rowid',
                                      (task_id, 'operator_input')):
        v = json.loads(values)
        out[v.get('key', '?')] = {k: (str(v[k])[:text_chars] if k in {'how', 'results'} else v[k])
                                  for k in ('path', 'sha256', 'bytes', 'how', 'results', 'artifact_id') if k in v}
    return out


def accepted_checks(host, task_id, node_id, limit=40, detail_chars=300):
    """Evidence accepted per output, with the capsule measurements that informed the node verdict."""
    from .node_check import node_verdict, signoffs
    node = next((n for n in _graph(host, task_id)['nodes'] if n['node_id'] == node_id), None)
    if not node or node['state'] != 'done' or not node.get('final_contract'):
        return {}
    verdict = node_verdict(host, task_id, node)
    if verdict is None or not verdict['passed'] or verdict['obs_id'] not in node['evidence_ids']:
        return {}
    parts = signoffs(host, task_id, node)
    out = {}
    for measurement in verdict.get('measurements', []):
        output = measurement['output']
        checks = []
        for cc, signoff in parts.items():
            if signoff['obs_id'] not in node['evidence_ids']:
                continue
            for row in signoff.get('measurements', []):
                if row['output'] != output:
                    continue
                receipt = row.get('verifier') or {}
                checks.extend(dict(cc=cc, tool=row['entry'].get('verifier'), stage_reached=receipt.get('stage_reached'),
                                   name=item.get('name'), status=item.get('status'),
                                   detail=str(item.get('detail'))[:detail_chars])
                              for item in receipt.get('checks', []))
        out[output] = dict(check=verdict['obs_id'], host_measurement=measurement['obs_id'],
                           signoffs={cc: part['obs_id'] for cc, part in parts.items() if output in part['candidates']},
                           checks=checks[:limit])
    return out


def _accepted(host, task_id, producer, output):
    """(the producer's accepted output as the done node cites it, or None; why not)."""
    from .node_check import accepted_output
    if producer['state'] != 'done':
        return None, f'{producer["node_id"]} is {producer["state"]}'
    try:
        check = accepted_output(host, task_id, producer, output)
    except ValueError as exc:
        return None, str(exc)[:300]
    value = dict(node_id=producer['node_id'], check=check['obs_id'], artifacts=check.get('source_artifacts', []),
                 **{k: check[k] for k in ('found', 'diff_sha256', 'head', 'node_verdict', 'cc_signoffs') if check.get(k)})
    if output == 'engine_map':
        from .scheduler_brief import _bounded, _evidence_how

        hypotheses = []
        for ref in (check.get('found') or {}).get('evidence_ids', [])[:8]:
            record = host.read(task_id, ref)
            proposed = (record.get('values') or {}).get('hypotheses')
            if record.get('kind') == 'engine_map' and isinstance(proposed, list) and proposed:
                hypotheses.append({'record': ref, 'hypotheses': _bounded(proposed, 768, _evidence_how(ref))})
        if hypotheses:
            value['engine_map_hypotheses'] = hypotheses
    return value, None


def _contract_input(task, name):
    from .contract import load_for_task
    try:
        declared = (load_for_task(task, task['contract_id']).get('inputs') or {}).get(name)
    except (OSError, ValueError):
        declared = None
    label = f'input {name} of contract {task["contract_id"]}'
    return dict(declared, input=label) if isinstance(declared, dict) else label


def _resolve(host, task, contract_node, graph_nodes, graph_node=None):
    """Inputs of a graph node. A producer named by node contract resolves to the one graph dependency of this node
    that implements it, and to the accepted output that done node cites (node_check.accepted_output); a sibling
    implementing the same contract, or an uncited later pass, never counts. Unresolved: value None and ``pending``."""
    live = [n for n in graph_nodes if n['state'] not in {'cancelled', 'superseded'}]
    if graph_node is None:  # callers without the graph node: the one live node implementing this contract
        mine = [n for n in live if n.get('node_contract') == contract_node.get('node_id')]
        graph_node = mine[0] if len(mine) == 1 else None
    depends = set((graph_node or {}).get('depends_on') or [])
    resolved = {}
    for item in contract_node.get('inputs', []):
        source = item['from']
        if source.startswith('task:'):
            resolved[item['name']] = {'from': source, 'value': task.get(source[5:])}
        elif source.startswith('contract:'):
            # The pinned declaration itself (digest, size, path), not just its name.
            resolved[item['name']] = {'from': source, 'value': _contract_input(task, source[9:])}
        else:
            producer, _, output = source.partition('.')
            matches = [n for n in live if n['node_id'] in depends and n.get('node_contract') == producer]
            if graph_node is None:
                value, why = None, f'no single graph node implements {contract_node.get("node_id")}'
            elif len(matches) != 1:
                value, why = None, (f'{graph_node["node_id"]} depends on {len(matches)} graph nodes implementing '
                                    f'{producer}; exactly one is needed')
            else:
                value, why = _accepted(host, task['task_id'], matches[0], output)
            resolved[item['name']] = {'from': source, 'value': value, **({'pending': why} if value is None else {})}
    return resolved


def remaining_limits(host, task_id, node_id, limits):
    kinds = _attempts(host, task_id, node_id)
    left = {}
    for limit, used_by in LIMIT_KINDS.items():
        if limit in limits:
            left[limit] = limits[limit] - sum(kind in used_by for kind in kinds)
    for limit in ('time_s', 'turns'):
        if limit in limits:
            left[limit] = limits[limit]  # advisory: the controller budget enforces wall clock and turns
    return left


def _existing_attempt(host, task_id, idem_key):
    return idem_key and host._db.execute('SELECT 1 FROM attempts WHERE task_id=? AND idem_key=?', (task_id, idem_key)).fetchone()


def charge(host, task_id, node_id, kind, idem_key=None):
    """Refuse a new job for a node that has used up its contract limit for that kind of job."""
    if _existing_attempt(host, task_id, idem_key):
        return  # an idempotent retry of a job already admitted
    task = host.get_task(task_id)
    graph_node = next((n for n in _graph(host, task_id)['nodes'] if n['node_id'] == node_id), None)
    if not graph_node or not graph_node.get('final_contract'):
        raise ValueError(f'Node {node_id} has no scheduler final for limit admission')
    contract_node = effective_contract(host, task_id, graph_node, _contracts(host, task))[0] or {}
    limits = contract_node.get('node_limits', {})
    for limit, used_by in LIMIT_KINDS.items():
        if kind in used_by and limit in limits and remaining_limits(host, task_id, node_id, limits)[limit] <= 0:
            raise ValueError(f'Node {node_id} has used its {limit} ({limits[limit]}) from its node contract')


def _capsule_effects(capsule, capability):
    import yaml
    from pathlib import Path
    declaration = yaml.safe_load((Path(__file__).with_name('ccs') / capsule / 'cc.yaml').read_text(encoding='utf-8'))
    return set(declaration['capabilities'][capability].get('changes', []))


def check_ceiling(contract_node, capsule, capability, *, effects=None):
    """The node contract's authority ceiling must allow what the capability does."""
    ceiling = contract_node.get('authority_ceiling') or {}
    effects = _capsule_effects(capsule, capability) if effects is None else set(effects)
    if 'effects' in ceiling and not effects <= set(ceiling['effects']):
        raise ValueError(f'{capsule}.{capability} needs {sorted(effects - set(ceiling["effects"]))}, '
                         f'beyond node {contract_node["node_id"]}\'s authority ceiling')
    workspace = ceiling.get('workspace')
    if workspace is not None and effects & {'workspace.read', 'workspace.write'} - WORKSPACE_EFFECTS[workspace]:
        raise ValueError(f'{capsule}.{capability} uses the workspace; node {contract_node["node_id"]} allows workspace {workspace}')


@contextmanager
def _node_lock(home, task_id, node_id):
    import fcntl
    import hashlib
    directory = home / 'locks'
    directory.mkdir(exist_ok=True)
    path = directory / ('node-' + hashlib.sha256(f'{task_id}\0{node_id}'.encode()).hexdigest()[:24] + '.lock')
    fd = os.open(path, os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


@contextmanager
def admitted(store, task_id, capability, inputs):
    """Admit a job that names a node; held while the job is submitted so limits cannot be raced."""
    from .scheduler_actions import require_running
    host = getattr(store, '_store', store)
    if capability in NODE_CAPABILITIES or capability in DECISION_STARTS or capability == 'lab_manager.send':
        require_running(host, task_id)
    if capability in DECISION_STARTS:
        from .taskgraph import dispatch_precondition
        node_id = inputs.get('node_id')
        dispatch_precondition(store, task_id, node_id)
        graph_node = next(n for n in _graph(host, task_id)['nodes'] if n['node_id'] == node_id)
        if not graph_node.get('final_contract'):
            raise ValueError(f'Node {node_id} needs a scheduler final before review')
        bind_dispatch(host, task_id, graph_node)
        yield
        return
    if capability not in NODE_CAPABILITIES:
        yield
        return
    from .taskgraph import dispatch_precondition
    task = host.get_task(task_id)
    contracts = _contracts(host, task)
    capsule, cap, kind = NODE_CAPABILITIES[capability]
    node_id = inputs.get('node_id')
    constraints = task.get('constraints') or {}
    if constraints.get('runtime_check_revision') and capability in {'capped_runner.start', 'lab.submit', 'lab.ab_submit'}:
        raise ValueError('Post-load checker revision permits scoring the recorded attempt only')
    approved = constraints.get('approved_model_packs')
    recipes = constraints.get('approved_capped_recipes')
    if recipes is not None:
        if capability in {'lab.submit', 'lab.ab_submit'}:
            raise ValueError('The task admits model loads only through its approved capped recipe')
        if capability == 'capped_runner.start' and (not node_id or inputs.get('recipe') not in recipes.get(node_id, [])):
            raise ValueError('The task admits this capped recipe only for its approved graph node')
    checkpoint = constraints.get('dispatch_checkpoint')
    if checkpoint and capability == 'builder.submit' and node_id != checkpoint['build_node']:
        raise ValueError('The dispatch checkpoint only admits candidate builds on its contracted build node')
    build_nodes = constraints.get('approved_build_nodes')
    if build_nodes is not None and capability == 'builder.submit':
        if node_id not in build_nodes or (inputs.get('request') or {}).get('config_image') != constraints.get('config_image'):
            raise ValueError('The task admits only its pinned config image build on the approved graph node')
    if approved is not None and capability == 'capped_runner.start':
        if not node_id:
            raise ValueError('The model-load ledger requires a node on every capped run')
        recipe = inputs.get('recipe')
        args = inputs.get('args') or {}
        if recipe in {'convert', 'quantize'} and not args.get('replay'):
            raise ValueError('The model-load ledger requires a receipt replay for production')
        if recipe == 'accuracy':
            raise ValueError('Accuracy loads are outside the model-load ledger')
        if recipe == 'serve':
            from pathlib import Path
            expected = approved.get(node_id)
            actual = Path(os.path.expandvars(str(args.get('model', '')))).expanduser().resolve()
            if not expected or actual != (host.home / 'packs' / expected).resolve():
                raise ValueError('This server load does not match the node and pack in the model-load ledger')
    if contracts is not None and capability == 'lab_manager.compose' and not node_id:
        raise ValueError('This task has node contracts: compose the lab package from its deliver node (node_id)')
    if not node_id and _graph(host, task_id)['nodes']:
        # Without its node a submission would escape the node's final contract, hold, authority and limits.
        raise ValueError(f'This task has node contracts: {capability} names the graph node it works for (node_id)')
    if not node_id:
        yield  # an uncontracted task, or a task-level operation
        return
    with _node_lock(host.home, task_id, node_id):
        graph = _graph(host, task_id)
        graph_node = next((n for n in graph['nodes'] if n['node_id'] == node_id), {})
        if contracts is not None:
            if not graph_node:
                raise ValueError('Dispatch node does not exist: ' + str(node_id))
            if graph_node.get('node_contract') and contract_node_named(contracts, graph_node['node_contract']) is None:
                raise ValueError(f'Node {node_id}: node contract {graph_node["node_contract"]} is not in the task '
                                 'contract; revise the graph before work starts')
        if contracts is not None and capability == 'lab_manager.compose' and graph_node['kind'] != 'deliver':
            raise ValueError(f'Node {node_id} is not the contracted deliver node; only it hands the engine to the lab manager')
        dispatch_precondition(store, task_id, node_id)
        contract_node, needs_final = effective_contract(host, task_id, graph_node, contracts, task)
        if needs_final:
            raise ValueError(f'Node {node_id} has a preliminary node contract; the scheduler finalizes it before work starts')
        if contracts is not None and capability == 'lab_manager.compose' and (
                not contract_node or contract_node['kind'] != 'deliver'):
            raise ValueError(f'Node {node_id} is not the contracted deliver node; only it hands the engine to the lab manager')
        if recipes is not None and capability == 'capped_runner.start' and \
                node_id in (constraints.get('halt_policy') or {}).get('step_nodes', []):
            reopened = graph_node.get('checks_after')
            released = False
            for event in graph['history']:
                if reopened == f'{task_id}:plan:{event["rev"]}':
                    released = False
                if event['origin'] == 'operator' and any(
                        item['node_id'] == node_id for item in event['patch'].get('release', [])):
                    released = True
            if not released:
                raise ValueError(f'Node {node_id} needs its recorded operator step release before measurement')
        staged = (contracts or {}).get('staged_release')
        if staged and capability == 'capped_runner.start' and contract_node and \
                contract_node['node_id'] == staged['runtime_stage'].split('.')[0]:
            from .node_check import accepted_delivery
            delivery = accepted_delivery(host, task_id, graph_node)
            if (inputs.get('args') or {}).get('request_id') != delivery['found']['request_id']:
                raise ValueError('The staged runtime must measure its accepted delivery request')
        if not graph_node or not is_finalized(contracts, graph_node):
            raise ValueError(f'Node {node_id} needs a scheduler final')
        if contract_node:
            check_ceiling(contract_node, capsule, cap)
        bind_dispatch(host, task_id, graph_node)
        if kind:
            charge(host, task_id, node_id, kind, inputs.get('idem_key'))
        yield


def contract_node_named(contracts, name):
    from .node_contract import node as contract_node_of
    return contract_node_of(contracts, name) if contracts and name else None


def contract_node_id(graph_id):
    """A deterministic schema-valid identity for a hand-written graph node."""
    import re
    from .node_finalize import digest
    return graph_id if re.fullmatch(r'[a-z][a-z0-9_]{0,31}', graph_id) else 'node_' + digest(graph_id)[:24]


def preliminary_for(task, graph_node, document):
    """Build the scheduler's immutable baseline from the task declaration or a hand-written plan node."""
    import re
    from .node_finalize import PRELIMINARY

    name = graph_node.get('node_contract')
    if name:
        declared = contract_node_named(document, name)
        if declared is None:
            raise ContractUnavailable(f'Node {graph_node["node_id"]} names unknown node contract {name}')
        return dict(declared, stage=PRELIMINARY)

    key = graph_node['node_id']
    check = graph_node.get('preliminary_check') if graph_node.get('final_contract') else graph_node.get('check')
    if check is None:
        defaults = (task.get('constraints') or {}).get('node_checks') or {}
        check = defaults.get(graph_node['kind'])
    if check is None:
        check = dict(outputs=[dict(name='result', kind='evidence', criteria=[graph_node['title'][:600]])],
                     ccs=[], verifier=dict(review=True))
    if 'ccs' not in check or not isinstance(check.get('verifier'), dict):
        raise ContractUnavailable(f'Node {key} must declare capsule checks and one node verifier')
    objective = graph_node['title']
    work = {}
    capability = graph_node.get('capability')
    if capability and re.fullmatch(r'[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*){2,}', capability):
        work = dict(capability=capability, helpful_ccs=[capability.rpartition('.')[0]])
    return dict(node_id=contract_node_id(key), kind=graph_node['kind'], objective=objective[:300],
                predecessors=[contract_node_id(dep) for dep in graph_node.get('depends_on', [])],
                hands_to='scheduler', work=work, stage=PRELIMINARY, **check)


def is_finalized(contracts, graph_node):
    """Whether the graph pins a scheduler-written final."""
    return bool(graph_node and graph_node.get('final_contract'))


def attempt_generation(host, task_id, node, graph=None):
    """Identity common to reviews, actor fix turns and worker sessions."""
    from .final_binding import _finalized_rev
    from .node_check import generation_of
    graph = graph or _graph(host, task_id)
    return generation_of(node, dict(digest=node.get('final_contract'),
                                    generation=_finalized_rev(graph, node['node_id'])))


def bind_dispatch(host, task_id, graph_node):
    """Dispatch of a finalized node: require its admitted final (final_binding.require_final). The first submission
    records what it is dispatched on (final_binding.dispatch_binding: dependencies, their cited accepted outputs,
    the inputs, source, contract pin, capsule and verifier releases); every later submission requires that binding
    to be current (final_binding.require_binding_current). Raises ValueError: nothing is submitted."""
    from .scheduler_actions import run_end
    if run_end(host, task_id):
        raise ValueError(f'Task {task_id}: scheduler has ended the run')
    resolver = _final_binding()
    node_id = graph_node['node_id']
    admitted = resolver.require_final(host, task_id, node_id, purpose='dispatch')
    if admitted.get('legacy'):
        raise ValueError(f'Node {node_id} needs a scheduler final before dispatch')
    frozen = resolver.frozen_binding(host, task_id, node_id)
    proposal = next(r for r in reversed(recorded_finals(host, task_id))
                    if r['node_id'] == node_id and r['digest'] == graph_node['final_contract'])
    expected = proposal['cc_releases']
    if frozen is None:
        roots = capsule_roots(selected_catalog(host, task_id, node_id))
        return resolver.freeze_binding(host, task_id, node_id, ccs_roots=roots, by='scheduler dispatch',
                                       expected_releases=expected)
    resolver.require_binding_current(host, task_id, node_id, frozen)
    if {cc: item['release'] for cc, item in frozen['releases'].items()} != expected:
        raise ValueError(f'Node {node_id}: dispatch capsule pins differ from the scheduler final')
    return frozen


def next_work(host, task_id):
    """The nodes that can run now and why the others cannot. Pure read."""
    from .node_check import _decision_state, effective_spec, node_verification_progress, outputs_of, pending
    from .scheduler_actions import current_source_preflight, fix_progress, latest_failure, run_end
    task = host.get_task(task_id)
    graph = _graph(host, task_id)
    nodes = {n['node_id']: n for n in graph['nodes']}
    try:
        contracts = _contracts(host, task)
    except ContractUnavailable as exc:  # fail closed: nothing runs or finalizes until the contract is readable
        return dict(schema='factory.next-work/1', task_id=task_id, graph_rev=graph['rev'],
                    planner=next((h.get('planner') for h in graph['history'] if h.get('origin') == 'seed'), None),
                    runnable=[], waiting={k: str(exc) for k, n in nodes.items()
                                          if n['state'] not in {'done', 'cancelled', 'superseded'}},
                    done=[k for k, n in nodes.items() if n['state'] == 'done'], delivered=False, to_finalize=[],
                    held=[k for k, n in nodes.items() if n.get('hold')], contract_problem=str(exc))
    constraints = task.get('constraints') or {}
    ended = run_end(host, task_id)
    checkpoint = constraints.get('dispatch_checkpoint')
    from .extensions import task_hooks
    guards = task_hooks('node_guard', task)
    finalize_ahead = constraints.get('finalize_ahead_of_dependencies')
    runnable, waiting, done, to_finalize = [], {}, [], []
    for node in graph['nodes']:  # planner order
        key = node['node_id']
        if node['state'] == 'done':
            done.append(key)
            continue
        if node['state'] in {'cancelled', 'superseded'}:
            continue
        if ended:
            waiting[key] = 'run ended: ' + ended['reason']
            continue
        if node.get('hold'):
            waiting[key] = 'held by operator: ' + node['hold']
            continue
        unfinished = [d for d in node['depends_on'] if nodes[d]['state'] != 'done']
        try:
            contract_node, needs_final = effective_contract(host, task_id, node, contracts, task)
        except ContractUnavailable as exc:
            waiting[key] = str(exc)
            continue
        if needs_final and node['state'] in {'proposed', 'ready'} and (not unfinished or finalize_ahead):
            waiting[key] = 'waiting for the scheduler to finalize its node contract'
            to_finalize.append(dict(node_id=key, node_contract=contract_node['node_id'], objective=contract_node['objective'],
                                    slots=[s['id'] for s in contract_node.get('slots', [])]))
            continue
        if needs_final and not unfinished:
            waiting[key] = f'{node["state"]}: a scheduler final can only be admitted before dispatch'
            continue
        if unfinished:
            waiting[key] = 'waiting for ' + ', '.join(unfinished)
            continue
        if checkpoint and key in checkpoint['protected_nodes']:
            from .dispatch_gate import require_eligible
            try:
                require_eligible(host, task_id, checkpoint, nodes)
            except ValueError as exc:
                waiting[key] = str(exc)
                continue
        try:  # extension guards (extensions.py); taskgraph.dispatch_precondition applies the same ones
            for guard, config in guards:
                guard(host, task_id, config, nodes, key)
        except ValueError as exc:
            waiting[key] = str(exc)
            continue
        finalized = is_finalized(contracts, node)
        frozen = None
        if finalized and node['state'] != 'failed':
            try:  # the admitted final, and the binding it was dispatched on, must still hold (pure read)
                resolver = _final_binding()
                resolver.require_final(host, task_id, key, purpose='dispatch')
                frozen = resolver.frozen_binding(host, task_id, key)
                if frozen is not None:
                    resolver.require_binding_current(host, task_id, key, frozen)
            except ValueError as exc:
                waiting[key] = 'final contract not dispatchable: ' + str(exc)[:500]
                continue
        spec = effective_spec(task, node)
        preflight = current_source_preflight(host, task_id, node) if finalized else None
        item = dict(node_id=key, kind=node['kind'], state=node['state'], title=node['title'],
                    objective=(contract_node or {}).get('objective', node['title']),
                    outputs=outputs_of(spec) if spec else [],
                    done_blocked_by=preflight['reason'] if preflight else pending(host, task, node))
        if contract_node:
            item.update(node_contract=contract_node['node_id'],
                        requirement_ids=contract_node.get('requirement_ids', []),
                        helpful_ccs=(contract_node.get('work') or {}).get('helpful_ccs', []),
                        bound_ccs=[entry['cc'] for entry in contract_node['ccs']],
                        capsule_checks=[dict(cc=cc['cc'], outputs=cc['outputs']) for cc in contract_node['ccs']],
                        verifier=contract_node['verifier'],
                        final_contract=node['final_contract'],
                        generation=attempt_generation(host, task_id, node, graph),
                        inputs=_resolve(host, task, contract_node, graph['nodes'], node),
                        limits_left=remaining_limits(host, task_id, key, contract_node.get('node_limits', {})),
                        authority_ceiling=contract_node.get('authority_ceiling', {}),
                        hands_to=contract_node['hands_to'],
                        **({'briefing': contract_node['briefing']} if contract_node.get('briefing') else {}))
            if finalized:
                if failure := latest_failure(host, task_id, node):
                    waiting[key] = 'awaiting scheduler repair: ' + failure['reason']
                    continue
                progress = (node_verification_progress(node, spec, frozen, _decision_state(host, task_id, node))
                            if not preflight and frozen and spec and 'ccs' in spec else None)
                if progress:
                    item['node_verification'] = progress
                else:
                    repairs = fix_progress(host, task_id, node, contract_node)
                    if repairs['findings']:
                        item['capsule_repairs'] = repairs
                    from .scheduler_actions import worker_brief_for
                    if said := worker_brief_for(host, task_id, node):
                        item['worker_brief'] = said
        if node['state'] == 'failed':
            waiting[key] = 'failed: ' + (node['reason'] or 'revise or supersede it')
            continue
        runnable.append(item)
    if ended:
        delivered = False
    elif contracts is not None:  # delivered = every node contract is done by some graph node
        done_contracts = {n.get('node_contract') for n in graph['nodes'] if n['state'] == 'done'}
        delivered = all(c['node_id'] in done_contracts for c in contracts['nodes'])
    else:
        delivered = bool(nodes) and all(n['state'] in {'done', 'cancelled', 'superseded'} for n in nodes.values())
    delivered_nodes = [n['node_id'] for n in graph['nodes'] if n.get('kind') == 'deliver' and n.get('state') == 'done']
    pending_deliveries = [n['node_id'] for n in graph['nodes']
                          if n.get('kind') == 'deliver' and n.get('state') not in {'done', 'cancelled', 'superseded'}]
    return dict(schema='factory.next-work/1', task_id=task_id, graph_rev=graph['rev'],
                planner=next((h.get('planner') for h in graph['history'] if h.get('origin') == 'seed'), None),
                runnable=runnable, waiting=waiting, done=done, delivered=delivered and not pending_deliveries,
                delivered_nodes=delivered_nodes, pending_deliveries=pending_deliveries,
                to_finalize=to_finalize,
                held=[n['node_id'] for n in graph['nodes'] if n.get('hold')])


def brief(work):
    """A compact form for the agent's turn message."""
    return dict(graph_rev=work['graph_rev'], done=work['done'], waiting=work['waiting'],
                delivered=bool(work.get('delivered')),
                delivered_nodes=list(work.get('delivered_nodes', ())),
                pending_deliveries=list(work.get('pending_deliveries', ())),
                runnable=[{k: item[k] for k in ('node_id', 'kind', 'objective', 'outputs', 'done_blocked_by', 'bound_ccs',
                                                 'helpful_ccs', 'inputs', 'limits_left', 'hands_to', 'briefing',
                                                 'worker_brief', 'final_contract', 'capsule_checks', 'verifier',
                                                 'capsule_repairs', 'node_verification', 'actor_kits') if k in item}
                          for item in work['runnable']],
                **({'to_finalize': [i['node_id'] for i in work['to_finalize']]} if work.get('to_finalize') else {}))


# -- preliminary -> final node contracts ------------------------------------------------------------

def recorded_finals(host, task_id):
    """Every admitted final node contract of the task, oldest first."""
    rows = host._db.execute('SELECT "values" FROM observations WHERE task_id=? AND kind=? ORDER BY created, rowid',
                            (task_id, FINAL_KIND))
    return [json.loads(r[0]) for r in rows]


def effective_contract(host, task_id, graph_node, contracts, task=None):
    """The scheduler final and whether the graph node still needs it."""
    from .node_finalize import digest
    if not graph_node:
        return None, True
    task = task or host.get_task(task_id)
    prelim = preliminary_for(task, graph_node, contracts)
    pin = graph_node.get('final_contract')
    if not pin:
        return prelim, True
    for record in reversed(recorded_finals(host, task_id)):
        if (record['digest'] == pin and record['node_id'] == graph_node['node_id']
                and record['generation'] == graph_node.get('checks_after')
                and (graph_node['state'] == 'done' or record['preliminary_digest'] == digest(prelim))
                and digest(record['final']) == pin):
            return record['final'], False
    raise ContractUnavailable(f'Node {graph_node["node_id"]} has no current scheduler final for pin {pin}')


def extra_capsules(host, binding):
    """Supplemental actor releases admitted for this exact dispatch."""
    return {cc: pin for _, record, _ in _host_records(host, binding['task_id'], EXTRA_CAPSULES_KIND)
            if record['node_id'] == binding['node_id'] and record['binding'] == binding['digest']
            for cc, pin in record['capsules'].items()}


def admit_extra_capsules(store, task_id, node_id, extra_cc_ids, *, reason):
    """Attach installed actor capabilities to a dispatched node for its next actor session."""
    from jiuwenswarm.ccv2.ccv2 import Host
    from . import plan_catalog
    from .cc_roles import release_kit
    from .node_check import _require_active_release
    from .profile_gaps import task_releases
    from .scheduler_actions import require_running
    from .scheduler_brief import ccs_root
    from .taskgraph import dispatch_precondition

    if not isinstance(extra_cc_ids, (list, tuple)) or not extra_cc_ids or not all(
        isinstance(cc, str) and cc.strip() for cc in extra_cc_ids
    ):
        raise ValueError('Extra capsules must be a nonempty list of installed CC IDs')
    if not isinstance(reason, str) or not reason.strip() or len(reason) > 4000:
        raise ValueError('Extra capsule admission needs a reason of at most 4000 characters')

    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = getattr(store, '_store', store)
    resolver = _final_binding()
    with host._transaction():
        require_running(host, task_id)
        dispatch_precondition(host, task_id, node_id)
        node = next(n for n in _graph(host, task_id)['nodes'] if n['node_id'] == node_id)
        task = host.get_task(task_id)
        if problems := _owner_problems(host, task, task_id, node):
            raise ValueError('; '.join(problems))
        binding = resolver.frozen_binding(host, task_id, node_id)
        if binding is None:
            raise ValueError(f'Node {node_id} needs a frozen dispatch before admitting extra capsules')
        resolver.require_binding_current(host, task_id, node_id, binding)
        final = resolver.require_final(host, task_id, node_id, purpose='capsule admission')['final']
        existing = extra_capsules(host, binding)
        additions = [cc for cc in dict.fromkeys(extra_cc_ids) if cc not in binding['releases'] and cc not in existing]
        if not additions:
            return {}

        reserved = selected_catalog(host, task_id, node_id)
        installed = catalog(include_nested=True, store=host, task_id=task_id)
        builtin = plan_catalog.load(qualified=task_releases(host, task_id))['capsules']
        capsules = Host(host.home / 'ccstore')
        allowed = set(task.get('allowed_effects', []))
        admitted = {}
        for cc in additions:
            pin = reserved.get(cc)
            if pin:
                release = pin['release']
            elif cc in installed:
                release = capsules.prepare(ccs_root() / installed[cc]['folder'])
            elif cc in builtin:
                release = capsules.prepare(builtin[cc]['path'])
            else:
                raise ValueError(f'Unknown installed capsule {cc!r}')
            declaration, bundle = capsules.release(release)
            if declaration['id'] != cc:
                raise ValueError(f'Installed release {release} does not belong to {cc}')
            caps = []
            for capability in release_kit(declaration, bundle, 'actor')['capabilities']:
                if pin and capability not in pin['capabilities']:
                    continue
                effects = set(declaration['capabilities'][capability].get('changes', []))
                if not effects <= allowed:
                    continue
                try:
                    check_ceiling(final, cc, capability, effects=effects)
                    _require_active_release(release, capability)
                except ValueError:
                    continue
                caps.append(capability)
            if not caps:
                raise ValueError(f'{cc} has no active actor capabilities within task and node authority')
            admitted[cc] = dict(release=release, capabilities=caps)
        return host_record(host, task_id, EXTRA_CAPSULES_KIND,
                           dict(node_id=node_id, binding=binding['digest'], capsules=admitted, reason=reason),
                           by='scheduler', module=__name__,
                           limitations='Supplemental actor capabilities for this dispatch generation.')


def actor_kits(host, binding):
    """Return only actor-visible materials and capabilities from the dispatch releases."""
    from jiuwenswarm.ccv2.ccv2 import Host
    from .cc_roles import release_kit

    from .scheduler_actions import selected_capsules
    bound = {cc: pin['release'] for cc, pin in binding['releases'].items()}
    selected = selected_capsules(host, binding['task_id'], binding['node_id'], bound_releases=bound)
    extras = extra_capsules(host, binding)
    from .profile_gaps import task_releases
    offered = task_releases(host, binding['task_id'])
    bound.update({cc: pin['release'] for cc, pin in extras.items()})
    capsules = Host(host.home / 'ccstore')
    kits = {}
    for cc, release in bound.items():
        declaration, bundle = capsules.release(release)
        kit = release_kit(declaration, bundle, 'actor')
        # Material names are read through the actor MCP under the same release pin.
        qualification = extras.get(cc) or selected.get(cc) or offered.get(cc)
        caps = kit['capabilities']
        if qualification and qualification['release'] == release:
            caps = [cap for cap in caps if cap in qualification['capabilities']]
        kits[cc] = dict(release=release, materials=list(kit['materials']), capabilities=caps)
    return kits


def selected_catalog(host, task_id, node_id):
    from .profile_gaps import task_releases
    from .scheduler_actions import selected_capsules
    if not node_id:
        return {}
    return task_releases(host, task_id) | selected_capsules(host, task_id, node_id)


def capsule_roots(selected):
    from pathlib import Path
    from .scheduler_brief import ccs_root
    return [*dict.fromkeys(Path(pin['folder']).parent for pin in selected.values()),
            ccs_root(), ccs_root() / 'expert_streaming' / 'components']


def clear_catalog_cache():
    from .cc_declaration import clear_declaration_cache
    clear_declaration_cache()


def catalog(*, profile=None, include_nested=False, store=None, task_id=None):
    """Read the live capsule inventory for the scheduler brief.

    Drops legacy nested ``*/components/*/cc.yaml`` sub-capsules by default and supports
    active-roster filtering via ``cc_roster.filter_catalog(found, profile=profile)``.
    """
    import yaml
    from .capsules import declarations, remember_source
    from .cc_declaration import parse_declaration
    from .profile_gaps import task_releases
    from .scheduler_brief import ccs_root, doc_purpose
    from jiuwenswarm.ccv2.roles import read_audience_roles

    root = ccs_root()
    qualified = task_releases(store, task_id) if store is not None and task_id is not None else {}
    found, seen = {}, {}
    for path in declarations(root, include_nested=include_nested):
        try:
            declaration = parse_declaration(path.read_text(encoding='utf-8'))
        except (OSError, yaml.YAMLError):
            continue
        if isinstance(declaration, dict) and declaration.get('id'):
            if not remember_source(seen, declaration['id'], path.parent, pin=qualified.get(declaration['id'])):
                continue
            purpose = declaration.get('purpose') or declaration.get('does') or declaration.get('summary') \
                or doc_purpose(path.parent, declaration)
            found[declaration['id']] = dict(version=str(declaration.get('version', '')), folder=str(path.parent.relative_to(root)),
                                            purpose=str(purpose)[:300],
                                            capabilities=sorted((declaration.get('capabilities') or {}).keys()))
            entry = found[declaration['id']]
            if 'profile_bindings' in declaration:
                entry['profile_bindings'] = declaration['profile_bindings']
            try:
                roles = read_audience_roles(declaration, path.parent)['capabilities']
            except ValueError as exc:
                entry['role_evidence_gap'] = str(exc)[:240]
            else:
                entry['capability_roles'] = {name: role['for'] for name, role in roles.items()}
    if profile:
        from . import cc_roster
        found = cc_roster.filter_catalog(found, profile=profile)
    for cc, pin in qualified.items():
        found[cc] = dict(pin, purpose='Qualified fixture operations offered for this task',
                         capability_roles={op: 'actor' for op in pin['capabilities']})
    return found


def _failures(host, task_id, graph, name):
    """What went wrong before for this node contract: failed or reopened nodes, and earlier finals."""
    finals = [r for r in recorded_finals(host, task_id) if r['node_contract'] == name]
    history = []
    for node in graph['nodes']:
        if (node.get('node_contract') or node['node_id']) != name:
            continue
        if node['state'] in {'failed', 'superseded', 'cancelled'} or node.get('retry_from'):
            history.append(dict(node_id=node['node_id'], state=node['state'], reason=node.get('reason', ''),
                                attempts=len(node['attempt_ids']), outcome=node.get('outcome')))
    return history, [dict(node_id=r['node_id'], digest=r['digest'], diff=r['diff'], rationale=r['rationale'])
                     for r in finals]


def finalize_brief(store, task_id, node_id, *, model_packet=False):
    """What the scheduler agent reads before it finalizes one node. Pure read (see scheduler_brief.py)."""
    from . import scheduler_brief
    brief = scheduler_brief.finalize_brief(store, task_id, node_id, model_packet=model_packet)
    ended = turn_outcomes(store, task_id, node_id)
    if ended and ended[-1].get('error'):
        last = ended[-1]
        brief['previous_turn'] = dict(record=last['obs_id'], outcome=last['outcome'], error=last['error'][:2000])
        budget = brief['bounds']['brief_chars']
        if scheduler_brief._size(brief) > budget:
            brief = scheduler_brief._fit(brief, budget, keep_capsules=model_packet)
    return brief


def planner_binding_advice(host, task, prelim):
    """Recognize the pinned preliminary contract installed by the native handoff."""
    return (any(slot['at'] == 'ccs' for slot in prelim.get('slots', []))
            and bool((task.get('constraints') or {}).get('contract_sha256'))
            and bool(task.get('contract_id'))
            and (host.home / task['contract_id']).resolve() in {
                (host.home / 'planner_handoff' / 'contract.json').resolve(),
                (host.home / 'planner_handoff' / task['task_id'] / 'contract.json').resolve(),
            })


def proposal_problems(contract, document, prelim, final, known, task=None, *, planner_advice=False):
    """Why a proposal cannot be admitted: its shape first (node_finalize.shape_problems inside check_final), then
    never-weaker against the preliminary contract, then the whole node-contract document with the final in place."""
    from .node_contract import problems
    from .node_finalize import check_final
    constraints = (task or {}).get('constraints')
    _c = constraints if isinstance(constraints, dict) else {}
    _no_extra_rev = bool(_c.get('exploratory_source_delivery') or _c.get('enforce_no_extra_review'))
    found = check_final(prelim, final, known_ccs=set(known), planner_advice=planner_advice, enforce_no_extra_review=_no_extra_rev)
    if found:
        return found
    if _c.get('lab_delivery') == 'custody':
        from .node_check import CheckError, _apply_engine_source_check_policy

        if any(item['cc'] == 'factory.builder' for item in final['ccs']):
            from .lab_compiled_delivery import compiled_task_pins

            delivery = _c.get('delivery') or {}
            if (prelim.get('kind') != 'build' or delivery.get('mode') == 'source_only'
                    or compiled_task_pins(contract) is None):
                return ['Lab Manager owns compilation and image builds for source custody. Bind a source delivery capsule.']
        for capsule in final['ccs']:
            for tool in (capsule.get('checker') or {}).get('tools', ()):
                cc, _, capability = tool['tool'].rpartition('.')
                try:
                    _apply_engine_source_check_policy(task, tool, dict(cc=cc, capability=capability),
                                                      dict(tool.get('inputs') or {}))
                except CheckError as exc:
                    found.append(str(exc))
        if found:
            return found
    if document and contract_node_named(document, prelim['node_id']) is not None:
        replaced = [final if n['node_id'] == prelim['node_id'] else n for n in document['nodes']]
        found = problems(dict(document, nodes=replaced), contract)
    return found or obligation_problems(task, final)


def assess_proposal(host, task, document, prelim, final, rationale, worker_brief=None, *, node_id=None):
    """Classify invalid agent input separately from a crash in host validation."""
    from .contract import load_for_task
    from .node_contract import dispatched_catalog
    from .node_finalize import shape_problems
    from .scheduler_actions import worker_brief_problems
    try:
        selected = selected_catalog(host, task['task_id'], node_id)
        with dispatched_catalog(host, task['task_id'], capsule_roots(selected),
                                candidate=(prelim['node_id'], selected) if selected else None):
            found = shape_problems(final)
        if not isinstance(rationale, str) or not rationale.strip():
            found.append('A final node contract needs a rationale')
        found += worker_brief_problems(host, task['task_id'], worker_brief, selected=selected)
        if found:
            return found, 'malformed', {}
        known = catalog(store=host, task_id=task['task_id'])
        known.update({cc: dict(pin, purpose='Qualified capsule offered to this node') for cc, pin in selected.items()})
        for entry in final.get('ccs', ()):
            if selected.get(entry['cc'], {}).get('origin_task') and entry['checker'].get('tools'):
                return ['An experimental profile release has only qualified actor operations'], 'refused', known
        work_cap = (final.get('work') or {}).get('capability', '')
        owner, _, cap = work_cap.rpartition('.')
        if owner in selected and cap not in selected[owner]['capabilities']:
            return [f'{work_cap} is outside the qualified actor capabilities'], 'refused', known
        with dispatched_catalog(host, task['task_id'], capsule_roots(selected),
                                candidate=(prelim['node_id'], selected) if selected else None):
            found = proposal_problems(load_for_task(task, task['contract_id']) if document else None,
                                      document, prelim, final, known, task,
                                      planner_advice=planner_binding_advice(host, task, prelim))
        return found, 'refused', known
    except Exception as exc:  # a host crash has its own durable turn outcome
        return [f'{type(exc).__name__}: {exc}'], 'host_error', {}


def obligation_problems(task, final):
    """node_contract.obligation_problems at admission. Evidence outputs count as host-checked when an extension
    host_check hook applies to the task or its contract (the hook decides them at closure)."""
    from .extensions import hooks, task_hooks
    from .node_contract import obligation_problems as uncovered
    hooked = bool(task_hooks('host_check', task or {})) if task else False
    if task and task.get('contract_id') and not hooked:
        from .contract import load_for_task
        contract = load_for_task(task, task['contract_id'])
        hooked = bool(hooks('host_check', contract.get('extensions') or {}, task))
    host_checked = {o['name'] for o in final.get('outputs', []) if o.get('kind') == 'evidence'} if hooked else set()
    return [f'no mandatory judge: {p} (enable node verifier review or provide an applicable host check)'
            for p in uncovered(final, host_checked)]


def preview_proposal(store, task_id, node_id, final, rationale):
    """Validate a rehearsal proposal without admitting work or changing graph state."""
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = getattr(store, '_store', store)
    task = host.get_task(task_id)
    document = _contracts(host, task)
    graph_node = next((n for n in _graph(host, task_id)['nodes'] if n['node_id'] == node_id), None)
    if not graph_node:
        raise ValueError(f'Unknown plan node: {node_id}')
    prelim = preliminary_for(task, graph_node, document)
    found, outcome, _ = assess_proposal(host, task, document, prelim, final, rationale, node_id=node_id)
    result = dict(node_id=node_id, validated=not found, admitted=False, problems=found,
                  final=final, rationale=rationale)
    if outcome == 'host_error':
        result['outcome'] = outcome
    host.append_observation(task_id, dict(kind='scheduler_dry_run_proposal', values=result,
        limitations='Planning rehearsal only. Predecessor evidence may still be pending.'))
    return {k: result[k] for k in ('node_id', 'validated', 'admitted', 'problems', 'outcome') if k in result}


# -- scheduler turns ---------------------------------------------------------------------------------------

def _turns(host, task_id):
    """turn_id -> (issued values, rowid, outcome values or None)."""
    found = {v['turn_id']: (v, rowid, None) for _, v, rowid in _host_records(host, task_id, TURN_KIND)}
    for obs_id, v, _ in _host_records(host, task_id, TURN_END_KIND):
        if v.get('turn_id') in found:
            issued, rowid, _ = found[v['turn_id']]
            found[v['turn_id']] = (issued, rowid, dict(v, obs_id=obs_id))
    return found


def issue_turn(store, task_id, node_id, attempt, *, deadline_s, mode='finalize', check_id=None):
    """Host: open one scheduler turn for one node. Returns the turn record and its token. ``mode`` revise: a turn
    after the failed check ``check_id`` (the scheduler may revise the final, request a capsule or replan).

    The token binds a proposal to this task and node, to the graph revision, preliminary digest and attempt
    generation the brief showed, and to a deadline. Admission (finalize) rechecks all of them; a closed turn's
    token admits nothing."""
    import hashlib
    import secrets
    from .node_finalize import digest
    host = getattr(store, '_store', store)
    graph = _graph(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if node is None:
        raise ValueError('Unknown plan node: ' + str(node_id))
    if mode not in TURN_MODES:
        raise ValueError('mode is one of ' + ', '.join(TURN_MODES))
    task = host.get_task(task_id)
    prelim = preliminary_for(task, node, _contracts(host, task))
    secret = secrets.token_hex(16)
    now = time.time()
    values = dict(turn_id=f'{node_id}-{attempt}-{secret[:8]}', node_id=node_id, attempt=attempt, graph_rev=graph['rev'],
                  brief_sha256=brief_view(graph, node_id), mode=mode, check_id=check_id,
                  preliminary_digest=digest(prelim) if prelim else None, generation=node.get('checks_after'),
                  token_sha256=hashlib.sha256(secret.encode()).hexdigest(), issued=now,
                  deadline=now + max(0, float(deadline_s)))
    host.append_observation(task_id, dict(kind=TURN_KIND, values=values,
                                          host_run=dict(by='controller', module='jiuwenswarm.factory.scheduler'),
                                          limitations='A scheduler turn was opened; its outcome record closes it.'))
    return dict(values, token=values['turn_id'] + '.' + secret)


def brief_view(graph, node_id):
    """Digest of what a node's scheduler brief rests on: the node, every node upstream of it and the graph's shape.
    A change elsewhere (a sibling's final admitted in a parallel run) leaves it unchanged, so it does not make an
    open turn on this node stale."""
    import hashlib
    by_id = {n['node_id']: n for n in graph['nodes']}
    upstream, stack = set(), [node_id]
    while stack:
        for dep in (by_id.get(stack.pop()) or {}).get('depends_on') or []:
            if dep not in upstream:
                upstream.add(dep)
                stack.append(dep)
    shape = sorted([n['node_id'], sorted(n.get('depends_on') or [])] for n in graph['nodes'])
    view = [by_id.get(node_id), [by_id[k] for k in sorted(upstream) if k in by_id], shape]
    return hashlib.sha256(json.dumps(view, sort_keys=True, default=str).encode()).hexdigest()


def _authenticated_turn(host, task_id, token):
    import hashlib
    if not isinstance(token, str) or token.count('.') != 1:
        return None
    turn_id, secret = token.split('.')
    entry = _turns(host, task_id).get(turn_id)
    if entry and hmac_equal(hashlib.sha256(secret.encode()).hexdigest(), entry[0]['token_sha256']):
        return entry
    return None


def turn_problems(host, task_id, token, node, prelim_digest, graph):
    """Why a proposal's turn token does not admit it now; empty when the turn is open and current. ``graph`` is the
    current plan view; a bare revision number is still accepted and compared as before."""
    if not isinstance(token, str) or token.count('.') != 1:
        return ['the proposal carries no valid scheduler turn token']
    turn_id = token.split('.')[0]
    entry = _authenticated_turn(host, task_id, token)
    if entry is None:
        return [f'no scheduler turn {turn_id} was issued for this task']
    issued, _, ended = entry
    found = []
    if ended is not None:
        found.append(f'scheduler turn {turn_id} has ended ({ended["outcome"]}); a late proposal is not admitted')
    if host._db.execute("""SELECT 1 FROM observations WHERE task_id=? AND kind=?
                           AND json_extract("values", '$.turn_id')=? AND json_extract("values", '$.outcome')='host_error'""",
                        (task_id, REFUSAL_KIND, turn_id)).fetchone():
        found.append(f'host validation crashed during scheduler turn {turn_id}; the turn cannot admit more proposals')
    if issued['node_id'] != node['node_id']:
        found.append(f'scheduler turn {turn_id} was issued for node {issued["node_id"]}')
    if time.time() > issued['deadline']:
        found.append(f'scheduler turn {turn_id} passed its deadline')
    graph_rev = graph['rev'] if isinstance(graph, dict) else graph
    if isinstance(graph, dict) and issued.get('brief_sha256'):
        if issued['brief_sha256'] != brief_view(graph, node['node_id']):
            found.append(f'the plan changed for this node, its upstream or the graph\'s shape (revision '
                         f'{issued["graph_rev"]} to {graph_rev}) since this turn\'s brief; the next turn reads it again')
    elif issued['graph_rev'] != graph_rev:
        found.append(f'the plan changed (revision {issued["graph_rev"]} to {graph_rev}) since this turn\'s brief; '
                     'the next turn reads it again')
    if issued['preliminary_digest'] != prelim_digest:
        found.append('the preliminary node contract changed since this turn\'s brief')
    if issued['generation'] != node.get('checks_after'):
        found.append('the node was reopened since this turn\'s brief')
    return found


def hmac_equal(a, b):
    import hmac
    return hmac.compare_digest(str(a), str(b))


NATIVE_EXHAUSTION_KIND = 'scheduler_native_iteration_exhaustion'


def record_native_exhaustion(store, task_id, node_id, attempt, mode, token):
    host = getattr(store, '_store', store)
    with host._transaction():
        entry = _authenticated_turn(host, task_id, token)
        if not entry:
            return
        issued, rowid, ended = entry
        if (ended or issued['node_id'] != node_id or issued['attempt'] != attempt or issued['mode'] != mode
                or _native_exhaustion(host, task_id, issued, rowid)):
            return
        host_record(host, task_id, NATIVE_EXHAUSTION_KIND, _native_identity(issued),
                    by='scheduler-agent', module=__name__,
                    limitations='The authenticated native Scheduler reached its iteration limit.')


def _native_identity(issued):
    return {name: issued[name] for name in ('turn_id', 'node_id', 'attempt', 'mode', 'brief_sha256',
                                            'preliminary_digest')}


def _native_exhaustion(host, task_id, issued, rowid):
    rows = host._db.execute(
        'SELECT "values", host_run FROM observations WHERE task_id=? AND kind=? AND rowid>?',
        (task_id, NATIVE_EXHAUSTION_KIND, rowid))
    identity = _native_identity(issued)
    return any(json.loads(author) == {'by': 'scheduler-agent', 'module': __name__}
               and json.loads(values) == identity for values, author in rows)


def _turn_outcome(host, task_id, issued, rowid, returncode):
    """(outcome, detail) of a turn from the records made after it opened, then the runner's return code."""
    from .scheduler_agent import ITERATION_EXHAUSTED, TRANSPORT_EXHAUSTED
    from .scheduler_actions import CC_REQUEST_KIND, END_KIND, MERGE_REOPEN_KIND, REPLAN_KIND, REVISION_KIND
    node_id = issued['node_id']
    kinds = (FINAL_KIND, REFUSAL_KIND, REVISION_KIND, CC_REQUEST_KIND, REPLAN_KIND, MERGE_REOPEN_KIND, END_KIND)
    rows = host._db.execute('SELECT obs_id, kind, "values", host_run FROM observations '
                            'WHERE task_id=? AND rowid>? AND kind IN '
                            f'({", ".join("?" * len(kinds))}) ORDER BY rowid', (task_id, rowid, *kinds))
    graph = _graph(host, task_id)
    graph_node = next((n for n in graph['nodes'] if n['node_id'] == node_id), {})
    mine = []
    for obs_id, kind, raw, author in rows:
        values = json.loads(raw)
        if values.get('node_id') != node_id:
            continue
        module = json.loads(author).get('module')
        if kind == FINAL_KIND:
            # Historical final records have no author field. The scheduler-owned
            # graph records the actual admission, independent of observations.
            allowed = (values.get('digest') == graph_node.get('final_contract')
                       and bool(graph_node.get('final_contract'))
                       and obs_id.startswith(f'{task_id}:final:{node_id}:'))
        else:
            if values.get('turn_id') not in (None, issued['turn_id']):
                continue
            if kind == REFUSAL_KIND:
                # Only the host writes this legacy refusal namespace.
                prefix = f'{task_id}:final-refused:{node_id}:'
                allowed = module == __name__ or (obs_id.startswith(prefix) and obs_id[len(prefix):].isdigit())
            else:
                allowed = module == 'jiuwenswarm.factory.scheduler_actions'
        if allowed:
            mine.append((obs_id, kind, values))
    refusals = [(obs_id, values) for obs_id, kind, values in mine if kind == REFUSAL_KIND]
    detail = dict(proposals=len(mine), refusals=len(refusals))
    if returncode == TRANSPORT_EXHAUSTED:
        detail['failure_classification'] = TRANSIENT_TRANSPORT
    for _, refusal in refusals:
        if refusal.get('outcome') == 'host_error' and refusal.get('turn_id') in (None, issued['turn_id']):
            return 'host_error', dict(detail, proposal_digest=refusal.get('proposal_digest'), problems=refusal['problems'])
    revise = issued.get('mode') == 'revise'
    for _, kind, v in mine:  # an action admitted in this turn decides it (a revise turn's final is its revision)
        if kind == REVISION_KIND:
            return 'revised', dict(detail, proposal_digest=v.get('digest'), revision=v.get('revision'))
        if kind == MERGE_REOPEN_KIND:  # a join's merge conflict: a predecessor reopened with a brief
            return 'revised', dict(detail, reopened=v.get('predecessor'))
        if kind == FINAL_KIND and not revise:
            return 'admitted', dict(detail, proposal_digest=v.get('digest'))
        if kind == CC_REQUEST_KIND:
            return 'cc_requested', detail
        if kind == REPLAN_KIND:
            return 'replan_requested', detail
        if kind == END_KIND:
            return 'ended', dict(detail, reason=v['reason'])
    if not revise and graph_node.get('final_contract'):  # admitted by an earlier turn: reconciled, nothing to retry
        return 'admitted', dict(detail, proposal_digest=graph_node['final_contract'], reconciled=True)
    if returncode == TRANSPORT_EXHAUSTED:
        return TRANSIENT_TRANSPORT, detail
    if returncode == ITERATION_EXHAUSTED:
        from .redact import sanitize

        current = [(obs_id, v) for obs_id, v in refusals if v.get('turn_id') in (None, issued['turn_id'])]
        if current:
            # A later malformed proposal cannot clear an earlier owner blocker.
            obs_id, refusal = next((row for row in reversed(current) if row[1].get('outcome') == 'owner_decision_needed'),
                                   current[-1])
            problems = [sanitize(' '.join(str(p).split()), encoding_errors='backslashreplace')[:300]
                        for p in (refusal.get('problems') or [])[:5]]
            detail.update(refusal_id=obs_id, refusal_outcome=refusal.get('outcome'), problems=problems)
        return SCHEDULER_ITERATION_EXHAUSTED, dict(detail, failure_classification=SCHEDULER_ITERATION_EXHAUSTED)
    if refusals:
        _, last = refusals[-1]
        outcome = last.get('outcome') if last.get('outcome') in TURN_OUTCOMES else 'refused'
        return outcome, dict(detail, proposal_digest=last.get('proposal_digest'),
                             problems=[str(p)[:300] for p in (last.get('problems') or [])[:5]])
    if returncode == 124:
        return 'timeout', detail
    if returncode == 69:  # scheduler_agent.UNAVAILABLE: model API configuration prevented the turn from starting
        return 'unavailable', detail
    if returncode not in (None, 0):
        return 'transport_error', detail
    if returncode == 0 and not revise and issued.get('brief_sha256') == brief_view(graph, node_id):
        return 'missing_final', dict(detail, reason=MISSING_FINAL_REASON)
    return 'no_proposal', detail


def close_turn(store, task_id, turn_id, returncode=None, *, outcome=None, error=None, preflight_blocked=None):
    """Host: record the one bounded outcome of a scheduler turn. Idempotent: a closed turn returns its record."""
    from . import run_pause

    host = getattr(store, '_store', store)
    paused = None
    with host._transaction():
        entry = _turns(host, task_id).get(turn_id)
        if entry is None:
            raise ValueError(f'No scheduler turn {turn_id} in task {task_id}')
        issued, rowid, ended = entry
        if ended is not None:
            return ended
        process_returncode = returncode
        if _native_exhaustion(host, task_id, issued, rowid):
            from .scheduler_agent import ITERATION_EXHAUSTED
            returncode = ITERATION_EXHAUSTED
        found, detail = _turn_outcome(host, task_id, issued, rowid, returncode)
        if process_returncode is not None and process_returncode != returncode:
            detail['process_returncode'] = process_returncode
        if error is not None:
            detail['error'] = error
            if found == 'no_proposal':
                found = 'transport_error'
        if outcome is not None and found == 'no_proposal':
            found = outcome
        node_id = issued['node_id']
        needs_hold = False
        if detail.get('failure_classification') == SCHEDULER_ITERATION_EXHAUSTED:
            from .scheduler_actions import prepare_iteration_repair

            detail.update(mode=issued['mode'], check_id=issued.get('check_id'), brief_sha256=issued.get('brief_sha256'))
            repair = (prepare_iteration_repair(host, task_id, issued, preflight_blocked)
                      if preflight_blocked and detail.get('refusal_outcome') != 'owner_decision_needed'
                      and not run_pause.current(host, task_id) else None)
            needs_hold = repair is None
            if repair:
                detail.update(actor_repair=repair, reason=repair['reason'])
            else:
                detail['reason'] = iteration_hold_reason(dict(node_id=node_id, **detail))
        row = host_record(host, task_id, TURN_END_KIND,
                          dict(turn_id=turn_id, node_id=node_id, attempt=issued['attempt'],
                               outcome=found, returncode=returncode, at=time.time(), **detail),
                          by='controller', module=__name__,
                          limitations='The outcome of one scheduler turn; the proposal records hold the detail.')
        if needs_hold:
            paused = _record_iteration_hold(host, task_id, row)
    if paused:
        run_pause._write(host, task_id, paused)
    if found == 'host_error':
        run_pause.pause(host, task_id, _host_error_reason(row), by='scheduler')
    return row


def iteration_hold_reason(ended):
    check = ended.get('check_id')
    target = f' on check {check}' if check else ''
    recovery = ('The authorized Actor repair did not resolve the check. ' if ended.get('actor_repair') else '')
    action = ('Review the cited check and resolve the blocker before resuming.' if check else
              'Review the node contract and its inputs before resuming.')
    if ended.get('refusal_outcome') == 'owner_decision_needed':
        action = 'Obtain an owner decision before resuming.'
    problems = ended.get('problems') or []
    refusal = f' Proposal refused: {problems[0]}' if problems else ''
    return f'Scheduler iteration limit reached for node {ended["node_id"]}{target}. {recovery}{action}{refusal}'


def exhausted_turn(store, task_id, node_id, check_id=None):
    """An exhausted input remains closed across Controller restarts."""
    brief = brief_view(_graph(store, task_id), node_id) if check_id is None else None
    return next((row for row in reversed(turn_outcomes(store, task_id, node_id))
                 if row.get('failure_classification') == SCHEDULER_ITERATION_EXHAUSTED
                 and row.get('check_id') == check_id
                 and (check_id is not None or row.get('brief_sha256') == brief)), None)


def _record_iteration_hold(host, task_id, ended):
    from . import run_pause
    if run_pause.current(host, task_id):
        return None
    return run_pause._record(host, task_id, dict(
        action='pause', reason=iteration_hold_reason(ended), by='scheduler', at=time.time(), cancel_jobs=False,
        failure_classification=SCHEDULER_ITERATION_EXHAUSTED, scheduler_turn=ended['turn_id']))


def hold_exhausted_turn(host, task_id, ended):
    from . import run_pause
    with host._transaction():
        paused = _record_iteration_hold(host, task_id, ended)
    if paused:
        run_pause._write(host, task_id, paused)


def _host_error_reason(outcome):
    return f'Host validation failed for node {outcome["node_id"]}: ' + ', '.join(outcome['problems'])


def seal_admitted_turn(store, task_id, node_id):
    """Seal an open finalize turn as soon as final_contract is durably admitted.

    Closing the turn revokes write authority for that turn token immediately so the
    controller can dispatch the node actor without waiting for post-admission LLM prose.
    """
    host = getattr(store, '_store', store)
    graph = _graph(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if not node or not node.get('final_contract'):
        return None
    sealed = None
    for turn_id, (issued, _rowid, ended) in _turns(host, task_id).items():
        if ended is not None or issued.get('node_id') != node_id or issued.get('mode', 'finalize') != 'finalize':
            continue
        sealed = close_turn(host, task_id, turn_id, None)
    return sealed


def reconcile_turns(store, task_id, running=()):
    """Close the turns a stopped controller left open (outcome from the records, else interrupted). Turns on the
    nodes in ``running`` are still in flight in this controller (a parallel run) and stay open."""
    host = getattr(store, '_store', store)
    from . import run_pause
    # A controller may have stopped after committing the host error but before recording its pause.
    # A subsequent operator resume acknowledges that pause; replay must never undo it.
    pauses = _host_records(host, task_id, run_pause.KIND)
    for _, values, rowid in _host_records(host, task_id, TURN_END_KIND):
        if values['outcome'] != 'host_error':
            continue
        prior = next((p for _, p, seq in reversed(pauses) if seq < rowid), None)
        if prior and prior['action'] == 'pause':
            continue
        reason = _host_error_reason(values)
        if not any(seq > rowid and p['action'] == 'pause' and reason in p['reason'] for _, p, seq in pauses):
            from .scheduler_actions import _pause_request
            _pause_request(host, task_id, reason)
    running = set(running)
    return [close_turn(host, task_id, turn_id, None, outcome='interrupted')
            for turn_id, (issued, _, ended) in _turns(host, task_id).items()
            if ended is None and issued['node_id'] not in running]


def turn_outcomes(store, task_id, node_id=None):
    host = getattr(store, '_store', store)
    return [dict(v, obs_id=o) for o, v, _ in _host_records(host, task_id, TURN_END_KIND)
            if node_id is None or v.get('node_id') == node_id]


# -- admission ---------------------------------------------------------------------------------------------

def _owner_problems(host, task, task_id, node):
    """Run-state reasons only the operator or the contract owner can resolve, rechecked inside admission."""
    from .run_pause import current as paused
    found = []
    if node.get('hold'):
        found.append(f'Node {node["node_id"]} is held by the operator: {node["hold"]}')
    pause = paused(host, task_id)
    if pause:
        found.append(f'the run is paused by {pause.get("by")}: {pause.get("reason")}')
    pin = (task.get('constraints') or {}).get('contract_sha256')
    if pin:
        from .contract import load_for_task
        from .contract_v2 import file_sha256
        try:
            actual = file_sha256(load_for_task(task, task['contract_id']).path)
        except (OSError, ValueError, AttributeError):
            actual = None
        if actual != pin:
            found.append('the task contract no longer matches the sha256 the owner pinned; the owner re-pins or revises')
    return found


def _refuse(host, task_id, node, values, now):
    refusals = host._db.execute('SELECT COUNT(*) FROM observations WHERE task_id=? AND kind=?',
                                (task_id, REFUSAL_KIND)).fetchone()[0]
    host._insert('observations', dict(
        obs_id=f'{task_id}:final-refused:{node["node_id"]}:{refusals + 1}', task_id=task_id, source_artifacts=[],
        kind=REFUSAL_KIND, values=dict(values, node_id=node['node_id'], node_contract=node.get('node_contract') or node['node_id'], created=now),
        error={}, host_run={'by': 'scheduler-agent', 'module': __name__}, confidence=None,
        limitations='A refused final node contract proposal; nothing ran.', created=now))


def _attempt_identity(host, task, graph, node, prelim, final, known):
    from .final_binding import release_digest
    from .node_finalize import digest
    from .run_record import planner_handoff_receipt
    from .scheduler_brief import ccs_root
    inputs = _resolve(host, task, prelim, graph['nodes'], node)
    bound = [entry['cc'] for entry in final['ccs']]
    versions = {cc: known[cc]['version'] for cc in bound}
    releases = {cc: known[cc].get('release') or release_digest(ccs_root() / known[cc]['folder']) for cc in bound}
    key = dict(final=digest(final), inputs=inputs, ccs=versions, source=task.get('source'),
               graph_dependencies=node['depends_on'])
    handoff = planner_handoff_receipt(host, task['task_id'])
    return dict(inputs=inputs, cc_versions=versions, cc_releases=releases,
                repeat_key=digest(dict(key, releases=releases)), version_key=digest(key),
                **({'planner_handoff_receipt': handoff['receipt']} if handoff else {}))


def _repeated(host, task_id, earlier, identity):
    from .final_binding import BINDING_KIND
    from .scheduler_actions import CC_REQUEST_KIND
    for final in earlier:
        if final['repeat_key'] == identity['repeat_key']:
            return True
        if 'cc_releases' in final or final['repeat_key'] != identity['version_key']:
            continue
        # Finals admitted before content pins can still have a dispatch receipt or a repair
        # request recording the old release. Attribute receipts to their admission in log order.
        rows = host._db.execute(
            'SELECT kind, "values", host_run FROM observations WHERE task_id=? AND kind IN (?, ?, ?) '
            "AND json_extract(\"values\", '$.node_id')=? ORDER BY rowid",
            (task_id, FINAL_KIND, BINDING_KIND, CC_REQUEST_KIND, final['node_id']))
        active = False
        pins = {}
        for kind, raw, writer in rows:
            values = json.loads(raw)
            if kind == FINAL_KIND:
                if active:
                    break
                active = values == final
            elif active and json.loads(writer):
                if kind == BINDING_KIND and values['final_digest'] == final['digest']:
                    pins.update({cc: pin['release'] for cc, pin in values['releases'].items() if pin['release']})
                elif kind == CC_REQUEST_KIND and values.get('target_release'):
                    pins.setdefault(values['target']['cc'], values['target_release'])
        if not any(cc in pins and pins[cc] != release for cc, release in identity['cc_releases'].items()):
            return True
    return False


def finalize(store, task_id, node_id, final, rationale, by='scheduler-agent', *, turn=None, automatic=False):
    """Admit or refuse a proposed final node contract. Control code: it never edits the proposal.

    Inside one transaction it rechecks the run state (operator hold, run pause, the owner's contract pin), the
    scheduler turn when one is given (``turn``: the host-issued token), then the proposal's shape, never-weaker
    against the preliminary contract, and the whole contract document.

    Admitted: the final contract is recorded (digest, readable ``diff`` and lossless ``edits`` from the preliminary
    one) and the graph node is marked finalized with the checks it implies. Admitted ahead of its dependencies
    (``finalize_ahead_of_dependencies``): admitted with ``ahead_of`` naming the unfinished dependencies and its inputs
    pending; it is a preview of the node's work and dispatches nothing until those dependencies are done, when the
    dispatch binding (final_binding) freezes their actual accepted outputs. Reopening a dependency unfinalizes it.
    Refused: the reasons and the outcome class (malformed, refused, stale, owner_decision_needed) are recorded and
    returned; nothing else changes. ``final=None`` with a rationale reports a spec gap: the preliminary contract cannot
    be met as written, so the planner or the contract owner decides. An exact repeat of an earlier final for the same
    node contract (same contract, inputs and capsule releases) is refused: something must change.
    """
    from .node_contract import check_spec
    from .node_finalize import EDITS_FORMAT, check_revision, diff, digest, edits
    from .scheduler_actions import attempts_used, max_attempts, require_running
    from .taskgraph import _apply_patch
    if hasattr(store, '_check'):
        store._check(task_id, write=True)
    host = getattr(store, '_store', store)
    with host._transaction():
        require_running(host, task_id)
        task = host.get_task(task_id)
        graph = _graph(host, task_id)
        nodes = {n['node_id']: n for n in graph['nodes']}
        node = nodes.get(node_id)
        if node is None:
            raise ValueError('Unknown plan node: ' + str(node_id))
        contracts = _contracts(host, task)
        prelim = preliminary_for(task, node, contracts)
        if node.get('final_contract'):
            raise ValueError(f'Node {node_id} already has a final node contract')
        if node['state'] not in {'proposed', 'ready'}:
            raise ValueError(f'Node {node_id} is {node["state"]}; only a node about to run is finalized')
        unfinished = [d for d in node['depends_on'] if nodes[d]['state'] != 'done']
        if unfinished and not (task.get('constraints') or {}).get('finalize_ahead_of_dependencies'):
            raise ValueError('Finalize a node when it can run; waiting for ' + ', '.join(unfinished))
        final_digest = digest(final) if isinstance(final, dict) else None
        prelim_digest = digest(prelim)
        name = node.get('node_contract') or node_id
        earlier = [r for r in recorded_finals(host, task_id) if r['node_contract'] == name]
        turn_id = turn.split('.')[0] if isinstance(turn, str) else None
        owner = _owner_problems(host, task, task_id, node)
        stale = turn_problems(host, task_id, turn, node, prelim_digest, graph) if turn is not None else []
        cap = max_attempts(task)
        if attempts_used(host, task_id, node_id) >= cap:
            owner.append(f'node {node_id} has used its {cap} attempts (constraints.scheduler.max_node_attempts)')
        identity = {}
        if automatic and (node.get('checks_after') or node.get('reopen') or 'retry_from' in node):
            return dict(admitted=False, node_id=node_id, outcome='revision_needed')
        if owner:
            found, outcome = owner + stale, 'owner_decision_needed'
        elif stale:
            found, outcome = stale, 'stale'
        elif final is None and isinstance(rationale, str) and rationale.strip():
            found, outcome = ['spec gap reported by the scheduler: the preliminary contract cannot be met as written; '
                              'the planner or the contract owner decides'], 'owner_decision_needed'
        else:
            found, outcome, known = assess_proposal(host, task, contracts, prelim, final, rationale, node_id=node_id)
            if not found and node.get('checks_after'):
                previous = next((r for r in reversed(earlier) if r['node_id'] == node_id
                                 and r['preliminary_digest'] == prelim_digest), None)
                if previous:
                    try:
                        found = check_revision(prelim, previous['final'], final, known_ccs=set(known),
                                               planner_advice=planner_binding_advice(host, task, prelim))
                    except Exception as exc:  # match the host-error handling of the preliminary comparison
                        found, outcome = [f'{type(exc).__name__}: {exc}'], 'host_error'
            if not found and automatic:
                found = _automatic_binding_problems(final, known)
            if not found:
                identity = _attempt_identity(host, task, graph, node, prelim, final, known)
                if automatic:
                    from .node_check import _require_active_release
                    from .node_contract import checker_tools

                    for _, tool in checker_tools(final):
                        cc, _, capability = tool['tool'].rpartition('.')
                        _require_active_release(identity['cc_releases'][cc], capability)
                    if not unfinished and any(item.get('pending') for item in identity['inputs'].values()):
                        found = ['The ready node has unresolved input evidence']
        if not found and not unfinished:
            if _repeated(host, task_id, earlier, identity) and not node.get('checks_after'):
                found = ['an identical final contract (same contract, inputs and capsule releases) already ran for '
                         f'{node.get("node_contract") or node_id} without completing; something must change']
        now = time.time()
        if found:
            if automatic:
                return dict(admitted=False, node_id=node_id, problems=found, outcome=outcome)
            _refuse(host, task_id, node, dict(by=by, problems=found, outcome=outcome, proposal_digest=final_digest,
                                              rationale=rationale if isinstance(rationale, str) else None,
                                              turn_id=turn_id, spec_gap=final is None), now)
            return dict(admitted=False, node_id=node_id, problems=found, outcome=outcome)
        changes = diff(prelim, final)
        record = dict(node_id=node_id, node_contract=node.get('node_contract') or node['node_id'], digest=final_digest,
                      preliminary_digest=prelim_digest, final=final, diff=changes,
                      edits=dict(format=EDITS_FORMAT, ops=edits(prelim, final)), rationale=rationale, by=by,
                      **identity, turn_id=turn_id,
                      generation=node.get('checks_after'), created=now,
                      **({'ahead_of': unfinished} if unfinished else {}))
        host._insert('observations', dict(
            obs_id=f'{task_id}:final:{node_id}:{len(earlier) + 1}:{final_digest[:12]}', task_id=task_id,
            source_artifacts=[], kind=FINAL_KIND, values=record, error={}, host_run={}, confidence=None,
            limitations='Admitted final node contract; it starts no work and accepts no output.', created=now))
        view = _apply_patch(host, task_id, {'finalize': [dict(node_id=node_id, digest=final_digest,
                                                                check=check_spec(final))]},
                            graph['rev'], 0, scheduler=True)
    return dict(admitted=True, outcome='admitted', node_id=node_id, digest=final_digest, diff=changes,
                graph_rev=view['rev'], bound_ccs=[entry['cc'] for entry in final['ccs']])


def _automatic_binding_problems(final, known):
    capability = (final.get('work') or {}).get('capability')
    if not capability:
        return []
    cc, _, name = capability.rpartition('.')
    info = known.get(cc, {})
    role = info.get('capability_roles', {}).get(name)
    if (cc not in {entry['cc'] for entry in final['ccs']}
            or name not in info.get('capabilities', ()) or role not in (None, 'actor', 'both')):
        return [f'{capability} is not an actor capability of the bound release']
    return []


def auto_finalize_ready(store, task_id, node_id=None, *, busy=(), stuck=(), work=None):
    """SC-05: Deterministically finalize ready nodes with zero scheduler LLM turns."""
    from .node_finalize import deterministic_final
    from .taskgraph import plan_get

    host = getattr(store, '_store', store)
    task = host.get_task(task_id)
    if work is None:
        work = next_work(host, task_id)
    candidates = work.get('to_finalize') or []
    if not candidates:
        return []
    graph = plan_get(host, task_id)
    nodes = {n['node_id']: n for n in graph['nodes']}
    contracts = _contracts(host, task)
    known = catalog(store=host, task_id=task_id)
    finalized = []
    for item in candidates:
        key = item['node_id']
        if node_id is not None and key != node_id:
            continue
        if key in busy or key in stuck:
            continue
        node = nodes.get(key)
        if not node:
            continue
        prelim = preliminary_for(task, node, contracts)
        if not prelim:
            continue
        try:
            selected = selected_catalog(host, task_id, key)
            proposed = deterministic_final(prelim, node, known.keys() | selected.keys())
            if proposed is None:
                continue
            res = finalize(host, task_id, key, proposed,
                           rationale='Deterministic ready-node binding (SC-05, zero model turns)',
                           by='scheduler-deterministic', automatic=True)
            if isinstance(res, dict) and res.get('admitted'):
                finalized.append(key)
            else:
                from . import telemetry
                telemetry.emit(
                    host.home,
                    'scheduler.auto_finalize_error',
                    task_id,
                    node_id=key,
                    error=f'finalize refused: {res}',
                )
        except Exception as exc:
            from . import telemetry
            telemetry.emit(
                host.home,
                'scheduler.auto_finalize_error',
                task_id,
                node_id=key,
                error=f'{type(exc).__name__}: {exc}',
            )
            continue
    return finalized


def check_cross_run_reuse(store, task_id, node_id):
    """SC-07: Check compatible prior receipts, in-flight attempts, or stable failures before dispatch."""
    from . import reuse, telemetry
    from .final_binding import dispatch_binding
    from .taskgraph import plan_get

    host = getattr(store, '_store', store)
    graph = plan_get(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if not node or not node.get('final_contract'):
        return dict(action='dispatch', compat_key=None, kind=node.get('kind') if node else None, record=None)
    try:
        binding = dispatch_binding(host, task_id, node_id)
    except Exception:
        return dict(action='dispatch', compat_key=None, kind=node.get('kind'), record=None)
    compat_key = binding.get('compat_digest')
    if not compat_key:
        return dict(action='dispatch', compat_key=None, kind=node.get('kind'), record=None)
    from .controller import read_tasks
    readable = set(read_tasks(host.get_task(task_id)))
    if hasattr(store, 'readable'):
        readable &= set(store.readable)
    decision = reuse.lookup_reusable(host, compat_key, node.get('kind', ''), exclude_task_id=task_id,
                                     readable_task_ids=readable)
    if decision['action'] != 'dispatch':
        obs_id = f'reuse:{node_id}:{compat_key[:16]}'
        try:
            host.append_observation(task_id, dict(
                obs_id=obs_id, kind='reuse_decision',
                values=dict(node_id=node_id, action=decision['action'], kind=node.get('kind'),
                            compat_key=compat_key, record=decision.get('record')),
                source_artifacts=[], limitations='cross-run compatibility lookup',
                host_run={'by': 'scheduler-reuse'},
            ))
        except Exception:
            pass
        try:
            telemetry.emit_reuse(host.home, task_id, action=decision['action'], kind=node.get('kind'),
                                 compat_key=compat_key, node_id=node_id, record=decision.get('record'))
        except Exception:
            pass
    return decision


def record_node_reuse(store, task_id, node_id, state, record_id, metadata=None):
    """SC-07: Record a completed node or deterministic stable failure in reuse_index."""
    from . import reuse
    from .final_binding import dispatch_binding, frozen_binding
    from .taskgraph import plan_get

    host = getattr(store, '_store', store)
    graph = plan_get(host, task_id)
    node = next((n for n in graph['nodes'] if n['node_id'] == node_id), None)
    if not node:
        return None
    binding = frozen_binding(host, task_id, node_id)
    compat_key = (binding or {}).get('compat_digest')
    if not compat_key and node.get('final_contract'):
        try:
            compat_key = dispatch_binding(host, task_id, node_id).get('compat_digest')
        except Exception:
            compat_key = None
    if not compat_key:
        return None
    return reuse.record_reusable_outcome(
        host, compat_key, node.get('kind', ''), task_id, node_id, record_id, state, metadata=metadata,
    )
