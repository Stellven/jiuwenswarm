"""History and diversity policy for scoring complete C/D/R variants."""
from collections import Counter, defaultdict
from collections.abc import Mapping
import math

from .tactics_ledger import MATRIX_NEGATIVE_OUTCOMES, matrix_negative_rules

NO_GAIN_OUTCOMES = {'zero_gain', 'no_gain'}
FAILED_OUTCOMES = MATRIX_NEGATIVE_OUTCOMES | {'failed'}


def _choices(row):
    choices = row.get('matrix_options') or row.get('choices')
    return choices if isinstance(choices, Mapping) else {}


def _choice_key(choices):
    return tuple(sorted((slot, option) for slot, option in choices.items() if option != 'stock'))


def _matches_scope(row, **scope):
    return all(not row.get(field) or row[field] == value for field, value in scope.items())


def _is_attempt(row, slot_names):
    choices = _choices(row)
    # Older full-choice rows are still usable. Unscoped, partial negative
    # lessons remain conjunction rules, even when a combo adds another option.
    return bool(choices and row.get('outcome') and (
        slot_names == choices.keys() or any(row.get(key) is not None for key in (
            'target_profile', 'model_id', 'base_commit', 'candidate_request_id', 'decode_gain_pct',
        )) or row.get('outcome') in NO_GAIN_OUTCOMES
    ))


class WaveHistory:
    """Index newest-first attempts and keep explicit negative rules separately."""

    def __init__(self, history, rules, *, slot_names, target_profile, model_id, base_commit):
        self.scope = dict(target_profile=target_profile, model_id=model_id, base_commit=base_commit)
        self.attempts = defaultdict(list)
        scoped = [row for row in history or () if isinstance(row, Mapping) and _matches_scope(row, **self.scope)]
        for row in scoped:
            if _is_attempt(row, slot_names):
                self.attempts[_choice_key(_choices(row))].append(row)
        self.rules = tuple(row for row in matrix_negative_rules(history=scoped) if not _is_attempt(row, slot_names))
        self.rules += tuple(row for row in rules if _matches_scope(row, **self.scope))

    def decision(self, choices, pack_id, *, profile, affinity):
        """Return blocked or revisited when a comparable negative attempt exists."""
        for row in self.attempts.get(_choice_key(choices), ()):
            if not _matches_scope(row, pack_id=pack_id):
                continue
            outcome = row['outcome']
            gain = row.get('decode_gain_pct')
            measured = type(gain) in (int, float) and math.isfinite(gain)
            if outcome in ('winner', 'promoted'):
                return None
            if outcome not in FAILED_OUTCOMES | NO_GAIN_OUTCOMES:
                if not measured:
                    continue
                if gain > 0:
                    return None
            # A changed measured bottleneck can invalidate a performance lesson,
            # but cannot resolve build or correctness failures.
            if ((outcome not in FAILED_OUTCOMES or outcome == 'regressed') and affinity > 0 and profile
                    and row.get('kernel_bottleneck') and row['kernel_bottleneck'] != profile['bottleneck_class']
                    and row.get('target_profile')
                    and row['target_profile'] == profile['provenance'].get('target_profile')):
                return 'revisited'
            return 'blocked'
        return None


def bottleneck_alignment(combo, bottleneck):
    """Recognize explicit intent and the roofline's existing bandwidth/launch inputs."""
    for _, option in combo.selections:
        if option.name == 'stock':
            continue
        inputs = option.prediction_inputs
        if 'target_bottleneck' in inputs:
            if inputs['target_bottleneck'] == bottleneck:
                return 1.0
            continue
        if bottleneck == 'memory_bw' and float(inputs.get('bw_eff_multiplier', 1)) > 1:
            return 1.0
        if bottleneck == 'launch_overhead' and (
            float(inputs.get('launch_ms_delta', 0)) < 0 or inputs.get('cuda_graph') is True
        ):
            return 1.0
    return 0.0


def select_diverse(ranked, groups, budget, *, max_dim_share=1.0):
    """Keep the best rank first, then prefer unused compute and other dimension choices.

    When ``max_dim_share < 1.0`` and ``budget >= 4``, caps how many slots any single
    non-compute dimension choice (e.g. a single D pack or R runtime) can take while
    alternatives outside that cap remain available.
    """
    if budget <= 0:
        return []
    if budget >= len(ranked) or not groups:
        return ranked[:budget]

    remaining = {}
    for rank, combo in enumerate(ranked):
        choices = combo.choices
        keys = tuple((dim, tuple(choices[name] for name in names)) for dim, names in groups.items())
        compute = keys[0] if keys and keys[0][0] == 'C' else None
        remaining[rank] = (combo, keys, compute)
    uses = Counter()
    selected = []
    cap = max(1, math.ceil(budget * float(max_dim_share))) if (max_dim_share < 1.0 and budget >= 4) else budget

    def diversity(item):
        rank, (_, keys, compute) = item
        over_cap = any(uses[key] >= cap for key in keys if key != compute)
        # Rotate compute choices. For data/runtime, trade one place in rank
        # per prior use so secondary diversity cannot bury strong interactions.
        return (1 if over_cap else 0), uses[compute], rank + sum(uses[key] for key in keys if key != compute), rank

    for _ in range(budget):
        rank, (combo, keys, _) = min(remaining.items(), key=diversity)
        del remaining[rank]
        selected.append(combo)
        uses.update(keys)
    return selected
