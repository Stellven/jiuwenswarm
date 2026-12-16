"""CDR combinatorial matrix composition, 3-stage pre-compile filtering, and effectiveness telemetry.

Bridges ``variant_matrix.py`` (orthogonal C x D x R slots + disjoint file globs +
post-Cartesian 3-stage filtering) with ``gui_wave_executor.py`` and the Cockpit
inspection hooks (``cdr-filter-report.json`` and ``predicted-heatmap.json``).
"""
from __future__ import annotations

import hashlib
import json
import math
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from . import cdr_calibrator, post_cartesian_predictor, variant_matrix

CDR_REPORT_SCHEMA = 'factory.cdr-filter-report/1'
CDR_HEATMAP_SCHEMA = 'factory.cdr-heatmap/1'


def _source_signature(combo: variant_matrix.VariantCombo) -> tuple[tuple[str, str], ...]:
    """Canonical key of only the source patches applied by ``combo`` (ignoring pure runtime/data flags)."""
    items = []
    for slot, option in sorted(combo.selections, key=lambda pair: pair[0].name):
        if option.patch:
            digest = option.patch_sha256 or hashlib.sha256(option.patch).hexdigest()
            items.append((slot.name, digest))
    return tuple(items)


def source_signature_digest(combo: variant_matrix.VariantCombo) -> str:
    sig = _source_signature(combo)
    payload = json.dumps(sig, separators=(',', ':')).encode('utf-8')
    return hashlib.sha256(payload).hexdigest()[:16]


def _spearman_rho(xs: Sequence[float], ys: Sequence[float]) -> float | None:
    n = len(xs)
    if n < 2:
        return None

    def _ranks(vals: Sequence[float]) -> list[float]:
        indexed = sorted(enumerate(vals), key=lambda p: p[1])
        ranks = [0.0] * n
        i = 0
        while i < n:
            j = i
            while j + 1 < n and indexed[j + 1][1] == indexed[i][1]:
                j += 1
            avg_rank = 0.5 * (i + j) + 1.0
            for k in range(i, j + 1):
                ranks[indexed[k][0]] = avg_rank
            i = j + 1
        return ranks

    rx = _ranks(xs)
    ry = _ranks(ys)
    mx = sum(rx) / n
    my = sum(ry) / n
    num = sum((a - mx) * (b - my) for a, b in zip(rx, ry))
    den_x = math.sqrt(sum((a - mx) ** 2 for a in rx))
    den_y = math.sqrt(sum((b - my) ** 2 for b in ry))
    if den_x == 0.0 or den_y == 0.0:
        return None
    return round(num / (den_x * den_y), 4)


def run_cdr_selection(
    slots: Sequence[variant_matrix.SlotSpec],
    *,
    wave_id: str,
    target_profile: str,
    deliveries_budget: int,
    dimension_shape: dict[str, int] | None = None,
    parent_winner: dict[str, str] | None = None,
    tactics_ledger: Sequence[Mapping[str, Any]] | None = None,
    tactic_history: Sequence[Mapping[str, Any]] | None = None,
    predictor: Callable[[variant_matrix.VariantCombo], float] | None = None,
    cartesian_cap: int = 4096,
    kernel_profile: Any = None,
    model_fully_resident: bool | None = None,
    base_commit: str | None = None,
    prior_reports: Sequence[Mapping[str, Any]] = (),
    exploration_ucb: float = 0.0,
    max_option_share: float = 0.5,
) -> tuple[list[variant_matrix.VariantCombo], dict[str, Any], dict[str, Any]]:
    """Run disjointness check + 3-stage pre-compile filter over arbitrary raw C x D x R pools.

    When ``prior_reports`` are provided, automatically:
      1. Extracts Stage-2 negative Tactics Ledger rules & attempt history via
         ``cdr_calibrator.extract_wave_lessons``.
      2. Fits online Predicted-vs-Actual residual calibration via
         ``cdr_calibrator.fit_cdr_calibration`` and wraps ``predictor``.
      3. Applies balanced ``(C, D, R)`` diversity (``max_option_share``) so a single
         over-predicted D or R option cannot monopolize the entire delivery budget.

    Returns ``(selected_combos, cdr_filter_report, predicted_heatmap)``.
    """
    variant_matrix.validate_slot_disjointness(slots)
    merged_ledger = list(tactics_ledger or ())
    merged_history = list(tactic_history or ())
    calibration = cdr_calibrator.fit_cdr_calibration(prior_reports, target_profile=target_profile)
    auto_lessons = cdr_calibrator.extract_wave_lessons(prior_reports, target_profile=target_profile)
    if auto_lessons['negative_rules']:
        merged_ledger.extend(auto_lessons['negative_rules'])
    if auto_lessons['history_rows']:
        merged_history.extend(auto_lessons['history_rows'])

    eff_predictor = (
        cdr_calibrator.calibrated_predictor(predictor, calibration, exploration_ucb=exploration_ucb)
        if predictor is not None
        else None
    )

    telemetry: dict[str, Any] = {}
    # Pull a slightly wider scored pool when applying balanced D/R diversity capping
    pool_limit = deliveries_budget
    if max_option_share < 1.0 and deliveries_budget >= 4:
        pool_limit = min(cartesian_cap, max(deliveries_budget * 3, deliveries_budget + 12))

    selected_pool = variant_matrix.plan_dimensional_wave(
        slots,
        dimension_shape=dimension_shape,
        parent_winner=parent_winner,
        max_combos=pool_limit,
        tactics_ledger=merged_ledger or None,
        tactic_history=merged_history or None,
        predictor=eff_predictor,
        ranking_mode='post_cartesian',
        cartesian_cap=cartesian_cap,
        kernel_profile=kernel_profile,
        model_fully_resident=model_fully_resident,
        target_profile=target_profile,
        base_commit=base_commit,
        telemetry_out=telemetry,
    )
    if len(selected_pool) > deliveries_budget:
        groups: dict[str, list[str]] = {}
        for s in sorted(slots, key=lambda item: item.name):
            dim = variant_matrix._slot_dimension(s)
            groups.setdefault(dim, []).append(s.name)
        ordered_groups = {k: groups[k] for k in ('C', 'D', 'R') if k in groups}
        selected = post_cartesian_predictor.select_diverse(
            selected_pool, ordered_groups, deliveries_budget, max_dim_share=max_option_share,
        )
    else:
        selected = list(selected_pool[:deliveries_budget])

    score_lookup: dict[tuple[tuple[str, str], ...], float | None] = {}
    for row in telemetry.get('selected_scores') or ():
        key = tuple(sorted((row.get('choices') or {}).items()))
        score_lookup[key] = row.get('score')

    unique_source_keys: dict[str, int] = {}
    matrix_rows: list[dict[str, Any]] = []
    for idx, combo in enumerate(selected, 1):
        combo_id = f'{wave_id}-{idx}'
        src_key = source_signature_digest(combo)
        reused = src_key in unique_source_keys
        unique_source_keys[src_key] = unique_source_keys.get(src_key, 0) + 1
        pred = score_lookup.get(tuple(sorted(combo.choices.items())))
        if pred is None and eff_predictor is not None:
            try:
                val = float(eff_predictor(combo))
                pred = round(val, 4) if math.isfinite(val) else None
            except Exception:
                pred = None
        matrix_rows.append({
            'combo_id': combo_id,
            'choices': dict(combo.choices),
            'source_key': src_key,
            'build_reused': reused,
            'predicted_tok_s': pred,
            'actual_tok_s': None,
            'parity': None,
            'status': 'planned',
            'gate_policy': variant_matrix.effective_gate_policy(combo),
        })

    raw_total = int(telemetry.get('raw_cartesian_count', len(selected)))
    trait_rej = int(telemetry.get('trait_pruned_count', 0))
    ledger_rej = int(telemetry.get('ledger_rule_pruned_count', 0)) + int(telemetry.get('history_pruned_count', 0))
    mem_rej = int(telemetry.get('memory_pruned_count', 0))
    after_traits = max(0, raw_total - trait_rej)
    after_ledger = max(0, after_traits - ledger_rej - mem_rej)
    selected_count = len(selected)
    scorer_pruned = max(0, after_ledger - selected_count)
    unique_builds = len(unique_source_keys)
    patch_count = sum(1 for s in slots for o in s.options if o.patch)

    slot_summary = [
        {
            'name': s.name,
            'slot_id': s.name,
            'dimension': variant_matrix._slot_dimension(s),
            'allowed_globs': list(s.owned_paths),
            'option_count': len(s.options),
            'options': [
                {
                    'name': o.name,
                    'patch_count': 1 if o.patch else 0,
                    'traits': sorted(o.cdr_traits),
                    'requires_traits': sorted(o.requires_traits),
                    'conflicts_with_traits': sorted(o.conflicts_with_traits),
                }
                for o in s.options
            ],
        }
        for s in sorted(slots, key=lambda item: item.name)
    ]

    report: dict[str, Any] = {
        'schema': CDR_REPORT_SCHEMA,
        'wave_id': wave_id,
        'target_profile': target_profile,
        'status': 'filtered',
        'deliveries_budget': deliveries_budget,
        'dimension_shape': dimension_shape,
        'disjoint_globs_verified': True,
        'calibration': {
            **calibration,
            'auto_negative_rules': len(auto_lessons['negative_rules']),
        },
        'slots': slot_summary,
        'funnel': {
            'patch_count': patch_count,
            'raw_total': raw_total,
            'rejected_traits': trait_rej,
            'after_traits': after_traits,
            'rejected_ledger': ledger_rej,
            'rejected_memory': mem_rej,
            'after_ledger': after_ledger,
            'rejected_scorer': scorer_pruned,
            'selected_top_k': selected_count,
            'unique_source_builds': unique_builds,
            'rejection_samples': list(telemetry.get('rejection_samples') or ()),
        },
        'matrix': matrix_rows,
        'effectiveness': {
            'measured_count': 0,
            'spearman_rho': None,
            'mae_tok_s': None,
            'top_3_hit': None,
            'unique_builds': unique_builds,
            'delivered_combos': selected_count,
            'compile_dedup_ratio': round(selected_count / unique_builds, 2) if unique_builds else 1.0,
            'filtered_out_combos': max(0, raw_total - selected_count),
        },
    }

    heatmap: dict[str, Any] = {
        'schema': CDR_HEATMAP_SCHEMA,
        'wave_id': wave_id,
        'target_profile': target_profile,
        'cells': [
            {
                'combo_id': r['combo_id'],
                'choices': r['choices'],
                'predicted_tok_s': r['predicted_tok_s'],
                'actual_tok_s': r['actual_tok_s'],
                'parity': r['parity'],
                'status': r['status'],
            }
            for r in matrix_rows
        ],
    }
    return selected, report, heatmap


def compose_unique_sources(
    base_repo: str | Path,
    base_ref: str,
    combos: Sequence[variant_matrix.VariantCombo],
    worktrees_root: str | Path,
) -> dict[str, Any]:
    """Compose each unique source-patch combination once into a detached worktree.

    Multiple runtime/data variants sharing identical source patches reuse the exact
    same composed worktree and compiled binary (0 redundant compiles).
    """
    root = Path(worktrees_root)
    root.mkdir(parents=True, exist_ok=True)
    composed: dict[str, variant_matrix.CompositionResult] = {}
    combo_to_key: dict[int, str] = {}
    for idx, combo in enumerate(combos):
        key = source_signature_digest(combo)
        combo_to_key[idx] = key
        if key not in composed:
            wt_dir = root / f'src-{key}'
            composed[key] = variant_matrix.compose_variant_tree(base_repo, base_ref, combo, wt_dir)
    return {
        'unique_sources': composed,
        'combo_to_source_key': combo_to_key,
        'unique_count': len(composed),
        'total_combos': len(combos),
    }


def attach_lab_effectiveness(
    cdr_report: Mapping[str, Any],
    lab_results: Sequence[Mapping[str, Any]],
) -> dict[str, Any]:
    """Merge measured Lab results into ``cdr_report`` and compute filter effectiveness metrics."""
    updated = json.loads(json.dumps(cdr_report))
    by_id = {str(r.get('id')): r for r in lab_results if r.get('id') and r.get('role') != 'baseline'}

    pred_vals: list[float] = []
    act_vals: list[float] = []
    measured_rows: list[tuple[float, float, str]] = []
    best_actual_id: str | None = None
    best_actual_tok = -1.0

    for row in updated.get('matrix') or ():
        cid = row['combo_id']
        lab = by_id.get(cid)
        if not lab:
            continue
        row['parity'] = lab.get('parity')
        row['status'] = lab.get('status') or ('measured' if lab.get('decode_tok_s') is not None else 'failed')
        actual = lab.get('decode_tok_s')
        if isinstance(actual, (int, float)) and math.isfinite(actual):
            row['actual_tok_s'] = round(float(actual), 4)
            if lab.get('parity') is True and float(actual) > best_actual_tok:
                best_actual_tok = float(actual)
                best_actual_id = cid
            pred = row.get('predicted_tok_s')
            if isinstance(pred, (int, float)) and math.isfinite(pred):
                pred_vals.append(float(pred))
                act_vals.append(float(actual))
                measured_rows.append((float(pred), float(actual), cid))

    rho = _spearman_rho(pred_vals, act_vals)
    mae = round(sum(abs(p - a) for p, a in zip(pred_vals, act_vals)) / len(pred_vals), 3) if pred_vals else None
    top_3_hit: bool | None = None
    if best_actual_id is not None and measured_rows:
        top3_predicted_ids = {cid for _, _, cid in sorted(measured_rows, key=lambda x: -x[0])[:3]}
        top_3_hit = best_actual_id in top3_predicted_ids

    eff = dict(updated.get('effectiveness') or {})
    eff.update({
        'measured_count': len(act_vals),
        'spearman_rho': rho,
        'mae_tok_s': mae,
        'top_3_hit': top_3_hit,
        'winner_combo_id': best_actual_id,
        'winner_actual_tok_s': round(best_actual_tok, 4) if best_actual_id else None,
    })
    updated['effectiveness'] = eff
    updated['status'] = 'completed'
    return updated


def write_cdr_artifacts(directory: str | Path, cdr_report: Mapping[str, Any], heatmap: Mapping[str, Any] | None = None) -> tuple[Path, Path]:
    """Persist ``cdr-filter-report.json`` and ``predicted-heatmap.json`` into a wave directory."""
    dest = Path(directory)
    report_path = dest / 'cdr-filter-report.json'
    report_path.write_text(json.dumps(cdr_report, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    hm = heatmap if heatmap is not None else {
        'schema': CDR_HEATMAP_SCHEMA,
        'wave_id': cdr_report.get('wave_id'),
        'target_profile': cdr_report.get('target_profile'),
        'cells': [
            {
                'combo_id': r['combo_id'],
                'choices': r['choices'],
                'predicted_tok_s': r['predicted_tok_s'],
                'actual_tok_s': r['actual_tok_s'],
                'parity': r['parity'],
                'status': r['status'],
            }
            for r in (cdr_report.get('matrix') or ())
        ],
    }
    heatmap_path = dest / 'predicted-heatmap.json'
    heatmap_path.write_text(json.dumps(hm, indent=2, sort_keys=True) + '\n', encoding='utf-8')
    return report_path, heatmap_path


def run_screened_sweep(
    combos: Sequence[variant_matrix.VariantCombo],
    *,
    wave_id: str,
    build_fn: Callable[[str, variant_matrix.VariantCombo], Any],
    screen_fn: Callable[[str, variant_matrix.VariantCombo, Any], Mapping[str, Any]],
    certify_fn: Callable[[str, variant_matrix.VariantCombo, Any], Mapping[str, Any]] | None = None,
    finalist_k: int = 3,
) -> dict[str, Any]:
    """Execute a compile-once, 2-stage screened GPU sweep across selected CDR combos.

    1. Deduplicates builds by ``source_signature_digest(combo)`` so each unique C source tree
       is compiled at most once across all D x R runtime/quant combinations.
    2. Runs fast Tier-1 ``screen_fn`` on every combo sharing a healthy build.
    3. Promotes the top ``finalist_k`` coherent/passing screened combos to ``certify_fn``
       (paired multi-rep measurement) when provided.
    """
    build_cache: dict[str, Any] = {}
    build_errors: dict[str, str] = {}
    screened: list[tuple[str, variant_matrix.VariantCombo, Any, dict[str, Any]]] = []
    results_by_id: dict[str, dict[str, Any]] = {}

    for idx, combo in enumerate(combos, 1):
        cid = f'{wave_id}-{idx}'
        src_key = source_signature_digest(combo)
        if src_key not in build_cache and src_key not in build_errors:
            try:
                build_cache[src_key] = build_fn(src_key, combo)
            except Exception as exc:
                build_errors[src_key] = str(exc)
        if src_key in build_errors:
            results_by_id[cid] = {
                'id': cid,
                'decode_tok_s': None,
                'parity': False,
                'status': 'build_failed',
                'error': build_errors[src_key],
            }
            continue
        artifact = build_cache[src_key]
        res = dict(screen_fn(cid, combo, artifact))
        res.setdefault('id', cid)
        results_by_id[cid] = res
        tok = res.get('decode_tok_s')
        if res.get('parity') is True and isinstance(tok, (int, float)) and math.isfinite(tok):
            screened.append((cid, combo, artifact, res))

    certified_ids: list[str] = []
    if certify_fn is not None and screened and finalist_k > 0:
        screened.sort(key=lambda item: -float(item[3]['decode_tok_s']))
        for cid, combo, artifact, _ in screened[:finalist_k]:
            cert = dict(certify_fn(cid, combo, artifact))
            cert.setdefault('id', cid)
            cert['certified'] = True
            results_by_id[cid] = cert
            certified_ids.append(cid)

    ordered = [results_by_id[f'{wave_id}-{idx}'] for idx in range(1, len(combos) + 1)]
    return {
        'results': ordered,
        'unique_builds': len(build_cache) + len(build_errors),
        'certified_ids': certified_ids,
        'screened_pass_count': len(screened),
    }
