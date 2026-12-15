"""Pluggable RSI predictor protocol, target-aware roofline fallback, and previous-best carryover resolver.

Designed so @sroygit's incoming RSI predictor plugs directly into the Scheduler's post-Cartesian
(C x D x R) joint ranking (#256) without changing Scheduler internals or hardcoding hardware/models.
"""
from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Protocol, runtime_checkable

from . import lab_quality, perf_predictor, tactics_ledger, targets


@dataclass(frozen=True)
class CandidateScore:
    """Unified prediction output for one full (C, D, R) candidate."""
    predicted_tok_s: float
    predicted_vram_mib: float
    expected_improvement: float
    uncertainty: float = 0.15
    rationale: str = ""
    source: str = "roofline_calibrated"
    metadata: dict = field(default_factory=dict)


@runtime_checkable
class PredictorProtocol(Protocol):
    """Contract for @sroygit's RSI predictor or any calibrated analytical predictor."""

    def score(
        self,
        combo,
        *,
        target_profile: str,
        history: Sequence[Mapping] = (),
        calibration: Mapping | None = None,
        parent_tok_s: float | None = None,
    ) -> CandidateScore:
        ...


class DefaultRooflinePredictor:
    """Target-aware roofline + historical interaction predictor (fallback before/alongside RSI model)."""

    def __init__(self, *, active_params_b: float | None = None, external_fn: Callable | None = None):
        self.active_params_b = active_params_b
        self.external_fn = external_fn

    def score(
        self,
        combo,
        *,
        target_profile: str,
        history: Sequence[Mapping] = (),
        calibration: Mapping | None = None,
        parent_tok_s: float | None = None,
    ) -> CandidateScore:
        if self.external_fn is not None:
            raw = self.external_fn(combo, target_profile=target_profile, history=history, calibration=calibration)
            if isinstance(raw, CandidateScore):
                return raw
            if isinstance(raw, Mapping):
                tok = float(raw.get("predicted_tok_s") or raw.get("score") or 0.0)
                return CandidateScore(
                    predicted_tok_s=tok,
                    predicted_vram_mib=float(raw.get("predicted_vram_mib") or 0.0),
                    expected_improvement=float(raw.get("expected_improvement", tok - (parent_tok_s or 0.0))),
                    uncertainty=float(raw.get("uncertainty", 0.10)),
                    rationale=str(raw.get("rationale") or "external RSI predictor"),
                    source=str(raw.get("source") or "rsi_model"),
                )
            tok = float(raw)
            return CandidateScore(
                predicted_tok_s=tok,
                predicted_vram_mib=0.0,
                expected_improvement=tok - (parent_tok_s or 0.0),
                source="rsi_model",
            )

        inputs: dict = {}
        pack: dict = {}
        launch_delta = 0.0
        bw_mult = 1.0
        interaction_bonus = 1.0
        cuda_graph = True
        spec_k = 1
        spec_al = 1.0
        traits: set[str] = set()

        for slot, opt in getattr(combo, "selections", ()):
            traits |= set(getattr(opt, "cdr_traits", ()) or ())
            pi = getattr(opt, "prediction_inputs", {}) or {}
            if isinstance(pi.get("pack"), Mapping):
                pack.update(pi["pack"])
            launch_delta += float(pi.get("launch_ms_delta", 0.0))
            bw_mult *= float(pi.get("bw_eff_multiplier", 1.0))
            interaction_bonus *= float(pi.get("interaction_bonus", 1.0))
            if "cuda_graph" in pi:
                cuda_graph = bool(pi["cuda_graph"])
            if "speculative_k" in pi:
                spec_k = max(spec_k, int(pi["speculative_k"]))
            if "speculative_al" in pi:
                spec_al = max(spec_al, float(pi["speculative_al"]))
            inputs[slot.name] = opt.name

        # Cross-dimension interaction check: speculative drafting requires rollback trait on hybrid Mamba
        if spec_k > 1 and "R:spec_requires_rollback" in traits and "C:mamba_rollback" not in traits:
            interaction_bonus *= 0.55

        # Penalize exact already-tried non-winner combos from history so repeated runs explore fresh CCs
        novelty_mult = 1.0
        seen_choices = {
            tuple(sorted((h.get("matrix_options") or h.get("choices") or {}).items()))
            for h in history
            if isinstance(h, Mapping) and (h.get("matrix_options") or h.get("choices"))
        }
        if tuple(sorted(inputs.items())) in seen_choices:
            novelty_mult = 0.85

        pred = perf_predictor.predict_candidate(
            pack,
            target_profile=target_profile,
            active_params_b=self.active_params_b,
            cuda_graph=cuda_graph,
            speculative_k=spec_k,
            speculative_al=spec_al,
            launch_ms_delta=launch_delta,
            bw_eff_multiplier=bw_mult,
            interaction_bonus=interaction_bonus,
            calibration=dict(calibration) if calibration else None,
        )
        tok = float(pred["predicted_decode_tok_s"]) * novelty_mult
        base = float(parent_tok_s) if parent_tok_s is not None else 0.0
        return CandidateScore(
            predicted_tok_s=round(tok, 2),
            predicted_vram_mib=float(pred["predicted_vram_mib"]),
            expected_improvement=round(tok - base, 2),
            uncertainty=0.12 if novelty_mult == 1.0 else 0.04,
            rationale=str(pred["rationale"]),
            source="roofline_calibrated",
            metadata={"fits_ram": pred["fits_ram"], "novelty_mult": novelty_mult},
        )


def choices_require_quality(slots, choices):
    """Identify any chosen non-stock option that declares a quality gate."""
    return any(option.name != 'stock' and choices.get(slot.name) == option.name
               and lab_quality.requires_quality(option.cdr_traits, option.gate_policy)
               for slot in slots for option in slot.options)


def _quality_allows_carryover(store, tactic, choices, slots, expected_quality_identity):
    required = (choices_require_quality(slots, choices)
                or lab_quality.requires_quality(tactic.get('cdr_traits', ()), tactic.get('gate_policy')))
    evidence_id = tactic.get('quality_evidence_id')
    task_id = tactic.get('task_id')
    request_id = tactic.get('candidate_request_id')
    if not all(isinstance(value, str) and value for value in (task_id, request_id)):
        return not (required or evidence_id)

    from . import lab_quality_report
    from .store import FactoryError

    try:
        measured = lab_quality_report.retained_candidate(store, task_id, request_id)
    except (FactoryError, KeyError, TypeError, ValueError, OSError):
        # A tactic naming a measured request cannot fall back to an unverified legacy winner.
        return False
    required = required or lab_quality.requires_quality(measured['cdr_traits'], measured['gate_policy'])
    if not required:
        return True
    if (not isinstance(evidence_id, str) or not evidence_id or measured['choices'] != choices
            or measured['identity'] != expected_quality_identity):
        return False
    return lab_quality_report.retained_quality_passes(
        store, task_id, evidence_id, candidate_id=measured['identity']['candidate_id'],
        choices=choices, candidate_identity=measured['identity'],
    )


def resolve_previous_best(
    tactics_store,
    *,
    target_profile: str | None = None,
    model_id: str | None = None,
    slots=None,
    choices=None,
    expected_quality_identity=None,
) -> dict | None:
    """Return the highest-verified prior Pareto winner choices from tactics_ledger for carryover.

    Use current slot declarations to apply quality policy to historical tactic records. If given,
    ``choices`` restricts the lookup to an exact prior winner. For a quality-gated
    record the host must supply the intended parent's executable, model and launch
    identity. No qualifying winner returns ``None``.
    """
    if tactics_store is None:
        return None
    slots = tuple(slots) if slots is not None else ()
    records = tactics_ledger.list_tactics(tactics_store)
    winners = []
    for rec in records:
        if not isinstance(rec, Mapping):
            continue
        vals = rec.get("values") if isinstance(rec.get("values"), Mapping) else rec
        if str(vals.get("outcome") or "").lower() != "winner":
            continue
        if target_profile and vals.get("target_profile") != target_profile:
            continue
        if model_id and vals.get("model_id") != model_id:
            continue
        selected = vals.get("matrix_options") or vals.get("parent_winner") or vals.get("choices")
        if isinstance(selected, Mapping) and selected and (choices is None or selected == choices):
            try:
                if not _quality_allows_carryover(tactics_store, vals, selected, slots, expected_quality_identity):
                    continue
            except ValueError:
                continue
            score = float(
                vals.get("measured_decode_tok_s")
                or vals.get("fresh_decode_mean")
                or vals.get("decode_tok_s")
                or vals.get("speedup_vs_stock")
                or 0.0
            )
            winners.append((score, dict(selected), vals))
    if not winners:
        return None
    winners.sort(key=lambda item: item[0], reverse=True)
    return winners[0][1]
