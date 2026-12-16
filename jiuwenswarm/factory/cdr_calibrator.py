"""Online Predicted-vs-Actual residual calibrator and auto-extracted Tactics Ledger lessons for CDR.

Closes the feedback loop between Wave N Lab measurements (``cdr-filter-report.json``)
and Wave N+1 Stage-2 pruning + Stage-3 ranking:
  1. ``fit_cdr_calibration`` learns regularized multiplicative corrections per ``(slot, option)``
     and per pairwise ``(slot_a=opt_a, slot_b=opt_b)`` interaction from prior waves.
  2. ``calibrated_predictor`` wraps any roofline/RSI predictor with those learned corrections
     and optional UCB exploration bonus for unseen options.
  3. ``extract_wave_lessons`` automatically extracts minimal failing conjunction rules
     (e.g. crashes / parity failures) for Stage-2 Tactics Ledger pruning and history rows
     for ``post_cartesian_predictor.WaveHistory``.
"""
from __future__ import annotations

from collections import defaultdict
from itertools import combinations
import math
from typing import Any, Callable, Mapping, Sequence


def _is_finite_pos(val: Any) -> bool:
    return isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val) and float(val) > 0.0


def _clamp(val: float, lo: float, hi: float) -> float:
    return max(lo, min(hi, val))


def _is_failure_row(row: Mapping[str, Any]) -> bool:
    if row.get('parity') is False:
        return True
    status = str(row.get('status') or '').lower()
    return status.startswith(('exit_', 'build_failed', 'server_timeout', 'crash', 'failed', 'error'))


def fit_cdr_calibration(
    prior_reports: Sequence[Mapping[str, Any]],
    *,
    target_profile: str | None = None,
    ridge_lambda: float = 2.0,
) -> dict[str, Any]:
    """Fit regularized multiplicative residual calibration from prior ``cdr-filter-report.json`` payloads."""
    lam = max(0.1, float(ridge_lambda))
    obs: list[tuple[dict[str, str], float, float]] = []
    waves_used: list[str] = []
    prior_maes: list[float] = []
    prior_rhos: list[float] = []

    for rep in prior_reports or ():
        if not isinstance(rep, Mapping):
            continue
        if target_profile and rep.get('target_profile') and rep.get('target_profile') != target_profile:
            continue
        wave_obs = 0
        for row in rep.get('matrix') or ():
            if not isinstance(row, Mapping):
                continue
            pred = row.get('predicted_tok_s')
            act = row.get('actual_tok_s')
            choices = row.get('choices')
            if _is_finite_pos(pred) and _is_finite_pos(act) and isinstance(choices, Mapping):
                obs.append(({str(k): str(v) for k, v in choices.items()}, float(pred), float(act)))
                wave_obs += 1
        if wave_obs > 0:
            waves_used.append(str(rep.get('wave_id') or f'wave-{len(waves_used) + 1}'))
            eff = rep.get('effectiveness') or {}
            if isinstance(eff.get('mae_tok_s'), (int, float)):
                prior_maes.append(float(eff['mae_tok_s']))
            if isinstance(eff.get('spearman_rho'), (int, float)):
                prior_rhos.append(float(eff['spearman_rho']))

    if not obs:
        return {
            'waves_used': [],
            'samples_used': 0,
            'global_scale': 1.0,
            'option_multipliers': {},
            'pair_multipliers': {},
            'option_uncertainty': {},
            'prior_mae_tok_s': None,
            'prior_spearman_rho': None,
        }

    # 1. Global scale (regularized geometric mean in log-space)
    log_ratios = [math.log(act / pred) for _, pred, act in obs]
    global_log = sum(log_ratios) / (len(log_ratios) + lam)
    global_scale = _clamp(math.exp(global_log), 0.25, 4.0)

    # 2. Coordinate-descent per-(slot, option) additive log-residuals (2 passes)
    # Accurately attributes error to the responsible slot (e.g. data_pack) without 1/K dilution.
    opt_log: dict[str, float] = {}
    opt_counts: dict[str, int] = defaultdict(int)
    for choices, _, _ in obs:
        for slot, opt in choices.items():
            key = f'{slot}={opt}'
            opt_log.setdefault(key, 0.0)
            opt_counts[key] += 1

    slots_order = sorted({slot for choices, _, _ in obs for slot in choices})
    for _ in range(3):
        for slot in slots_order:
            buckets: dict[str, list[float]] = defaultdict(list)
            for choices, pred, act in obs:
                if slot not in choices:
                    continue
                other = sum(opt_log.get(f'{s}={o}', 0.0) for s, o in choices.items() if s != slot)
                rem = math.log(act / (pred * global_scale)) - other
                buckets[f'{slot}={choices[slot]}'].append(rem)
            for key, vals in buckets.items():
                opt_log[key] = _clamp(sum(vals) / (len(vals) + lam * 0.5), math.log(0.5), math.log(2.0))

    option_multipliers: dict[str, float] = {k: round(math.exp(v), 4) for k, v in opt_log.items()}
    option_uncertainty: dict[str, float] = {}
    opt_sq_err: dict[str, list[float]] = defaultdict(list)
    for choices, pred, act in obs:
        est_log = sum(opt_log.get(f'{s}={o}', 0.0) for s, o in choices.items())
        err = math.log(act / (pred * global_scale)) - est_log
        for slot, opt in choices.items():
            opt_sq_err[f'{slot}={opt}'].append(err * err)
    for key, sqs in opt_sq_err.items():
        var = sum(sqs) / max(1, len(sqs))
        option_uncertainty[key] = round(min(0.25, math.sqrt(var) + 0.08 / math.sqrt(len(sqs) + 1)), 4)

    # 3. Pairwise interaction residuals (e.g. data_pack x runtime_exec)
    pair_residuals: dict[str, list[float]] = defaultdict(list)
    for choices, pred, act in obs:
        keys = sorted(f'{slot}={opt}' for slot, opt in choices.items())
        opt_factor = math.exp(sum(opt_log.get(k, 0.0) for k in keys))
        rem = math.log(act / (pred * global_scale * opt_factor))
        for k1, k2 in combinations(keys, 2):
            pair_residuals[f'{k1}|{k2}'].append(rem)

    pair_multipliers: dict[str, float] = {}
    pair_lam = lam * 1.5
    for pkey, vals in pair_residuals.items():
        mean_log = sum(vals) / (len(vals) + pair_lam)
        mult = _clamp(math.exp(mean_log), 0.65, 1.5)
        if abs(mult - 1.0) >= 0.005:
            pair_multipliers[pkey] = round(mult, 4)

    return {
        'waves_used': waves_used,
        'samples_used': len(obs),
        'global_scale': round(global_scale, 4),
        'option_multipliers': option_multipliers,
        'pair_multipliers': pair_multipliers,
        'option_uncertainty': option_uncertainty,
        'prior_mae_tok_s': round(prior_maes[-1], 3) if prior_maes else None,
        'prior_spearman_rho': round(prior_rhos[-1], 4) if prior_rhos else None,
    }


def calibrated_predictor(
    base_predictor: Callable[[Any], float],
    calibration: Mapping[str, Any] | None,
    *,
    exploration_ucb: float = 0.0,
) -> Callable[[Any], float]:
    """Wrap ``base_predictor`` with online learned residual multipliers and optional UCB bonus."""
    if not calibration or not calibration.get('samples_used'):
        return base_predictor

    global_scale = float(calibration.get('global_scale', 1.0))
    opt_mults: Mapping[str, float] = calibration.get('option_multipliers') or {}
    pair_mults: Mapping[str, float] = calibration.get('pair_multipliers') or {}
    opt_unc: Mapping[str, float] = calibration.get('option_uncertainty') or {}
    ucb = max(0.0, float(exploration_ucb))

    def _predict(combo: Any) -> float:
        raw = float(base_predictor(combo))
        if not math.isfinite(raw) or raw <= 0.0:
            return raw
        choices = getattr(combo, 'choices', None) or {}
        keys = sorted(f'{slot}={opt}' for slot, opt in choices.items())
        if not keys:
            return round(raw * global_scale, 4)

        opt_factor = math.exp(sum(math.log(float(opt_mults.get(k, 1.0))) for k in keys))

        pair_logs = [math.log(float(pair_mults[f'{k1}|{k2}'])) for k1, k2 in combinations(keys, 2) if f'{k1}|{k2}' in pair_mults]
        pair_factor = math.exp(sum(pair_logs) / len(pair_logs)) if pair_logs else 1.0

        est = raw * global_scale * opt_factor * pair_factor
        if ucb > 0.0:
            unc = sum(float(opt_unc.get(k, 0.14)) for k in keys) / len(keys)
            est *= (1.0 + ucb * unc)
        return round(est, 4)

    return _predict


def extract_wave_lessons(
    prior_reports: Sequence[Mapping[str, Any]],
    *,
    target_profile: str | None = None,
    model_id: str | None = None,
) -> dict[str, list[dict[str, Any]]]:
    """Extract Stage-2 negative Tactics Ledger rules and WaveHistory attempt rows from prior waves.

    For crashes / parity failures, finds the minimal distinguishing subset of non-stock choices
    (size 1 or 2 when available) that never appeared in any passing row, so Wave N+1 prunes the
    root failing interaction without over-blocking healthy siblings.
    """
    negative_rules: list[dict[str, Any]] = []
    history_rows: list[dict[str, Any]] = []
    seen_rule_keys: set[tuple[tuple[str, str], ...]] = set()

    passing_choices: list[dict[str, str]] = []
    failing_rows: list[tuple[dict[str, str], str, str]] = []

    for rep in prior_reports or ():
        if not isinstance(rep, Mapping):
            continue
        rep_target = str(rep.get('target_profile') or target_profile or '')
        if target_profile and rep_target and rep_target != target_profile:
            continue
        wave_id = str(rep.get('wave_id') or 'prior-wave')
        winner_id = (rep.get('effectiveness') or {}).get('winner_combo_id')

        for row in rep.get('matrix') or ():
            if not isinstance(row, Mapping):
                continue
            raw_choices = row.get('choices')
            if not isinstance(raw_choices, Mapping):
                continue
            choices = {str(k): str(v) for k, v in raw_choices.items()}
            cid = str(row.get('combo_id') or '')
            if _is_failure_row(row):
                reason = f"Auto-extracted from {wave_id}/{cid}: status={row.get('status')}, parity={row.get('parity')}"
                failing_rows.append((choices, reason, rep_target))
                history_rows.append({
                    'matrix_options': choices,
                    'outcome': 'failed',
                    'target_profile': rep_target or None,
                    'model_id': model_id,
                    'reason': reason,
                })
            elif _is_finite_pos(row.get('actual_tok_s')) and row.get('parity') is not False:
                passing_choices.append(choices)
                history_rows.append({
                    'matrix_options': choices,
                    'outcome': 'winner' if (winner_id and cid == winner_id) else 'measured',
                    'target_profile': rep_target or None,
                    'model_id': model_id,
                    'actual_tok_s': float(row['actual_tok_s']),
                })

    def _matches_any_pass(subset: Mapping[str, str]) -> bool:
        return any(all(p.get(k) == v for k, v in subset.items()) for p in passing_choices)

    for choices, reason, rep_target in failing_rows:
        non_stock = sorted((k, v) for k, v in choices.items() if v != 'stock')
        if not non_stock:
            continue
        minimal: dict[str, str] | None = None
        # Prefer smallest distinguishing conjunction (size 1, then size 2, then full non-stock)
        for size in (1, 2):
            if len(non_stock) < size:
                continue
            for comb in combinations(non_stock, size):
                cand = dict(comb)
                if not _matches_any_pass(cand):
                    minimal = cand
                    break
            if minimal is not None:
                break
        if minimal is None:
            minimal = dict(non_stock)
        rkey = tuple(sorted(minimal.items()))
        if rkey in seen_rule_keys:
            continue
        seen_rule_keys.add(rkey)
        negative_rules.append({
            'outcome': 'failed',
            'matrix_options': minimal,
            'target_profile': rep_target or None,
            'reason': reason,
        })

    return {
        'negative_rules': negative_rules,
        'history_rows': history_rows,
    }
