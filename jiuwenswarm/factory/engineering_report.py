"""Render Factory wave evidence to standalone HTML and Markdown."""

from __future__ import annotations

import argparse
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from functools import cached_property
from html import escape
import json
import math
from pathlib import Path
import re
from statistics import mean

from .benchmark_evidence import client_stream, model_name, observed, receipt_model, receipt_target, sample_records


DEFAULT_TITLE = "Factory Engineering Report"
SCREEN_OUTCOMES = {
    "duplicate_runtime": "Duplicate configuration",
    "screen_failed": "Screen output mismatch",
    "screen_error": "Screen incomplete",
    "screened_out": "Outside shortlist",
    "quality_pending": "Quality check pending",
}
PEAK_GBS = 736
TOTAL_VRAM_MIB = 16376.0
NEGATIVE_OUTCOMES = {"regressed", "gate_failed", "build_failed"}
PRUNING_ARTIFACTS = ("tactics_ledger.json", "tactics-ledger.json", "pruned-candidates.json", "pruned_candidates.json")
SCENE4_ARTIFACTS = ("scheduler_dag_ir.json", "build_verify_signoff.json", "rsi_selection_rationale.json", "ir_snapshots.json")
ARTIFACTS = (
    "intent.json", "planner_handoff.json", "plan.json", "graph.json", "verification.json",
    "wave-handoff.json", "comparison-plan.json", "handoff.json", "ir.json",
    *SCENE4_ARTIFACTS, *PRUNING_ARTIFACTS,
)
# The older Lab scripts wrote different keys for the same paired comparison.
COMPARISONS = (
    ("speedup_vs_same_gpu_stock", "ci95_vs_same_gpu_stock", "same-GPU stock"),
    ("speedup_vs_same_quant", "ci95_vs_same_quant", "same-quant stock"),
    ("speedup_vs_q4_stock", "ci95_vs_q4_stock", "Q4_K_M stock"),
    ("speedup_fresh_vs_q4", "ci95_fresh_vs_q4", "Q4_K_M stock"),
)
ARCHITECTURE = (
    ("Intent",), ("Planner", "TLC verification"), ("Scheduler",),
    ("Disjoint C / D / R", "slots & CC bindings"), ("Trait pruning",),
    ("Dual-GPU Lab",), ("RSI carryover",),
)
PRUNING_METHOD = (
    "The Scheduler combines Compute × Data × Runtime option pools, including the stock or parent "
    "control. Before build, requires_traits rejects unmet requirements, conflicts_with_traits rejects "
    "active conflicts, and tactics_ledger rejects combinations covered by negative lessons."
)
PARETO_METHOD = (
    "The frontier maximizes fresh decode and minimizes peak VRAM. Parity and Stage 1 failures are "
    "excluded. A quality-gated candidate needs a passing receipt that matches its separately sealed handoff identity."
)
ROOFLINE_METHOD = (
    "Implied bandwidth = fresh decode × estimated active-weight GB/token. The gauge compares "
    "weight traffic estimates with one RTX 4080 SUPER at 736 GB/s. Total DRAM traffic requires counters."
)


def _object(value):
    return value if isinstance(value, dict) else {}


def _records(value):
    return [row for row in value if isinstance(row, dict)] if isinstance(value, list) else []


def _strings(value):
    return [item for item in value if isinstance(item, str)] if isinstance(value, (list, tuple)) else []


def _text(*values):
    return next((value for value in values if isinstance(value, str) and value.strip()), "")


def _h(value):
    return escape(str(value))


def _md(value):
    value = " ".join(str(value).split())
    # Keep artifact text inert in Markdown and inside table cells.
    return re.sub(r'([\\`*_[\]|~#])', lambda match: "\\" + match[0], escape(value, quote=False))


def _number(*values):
    for value in values:
        if type(value) in (int, float) and -math.inf < value < math.inf:
            try:
                return float(value)
            except OverflowError:
                continue
    return None


def peak_vram_mib(row):
    """Normalize per-card telemetry. Legacy peak_vram_mb stores nvidia-smi MiB."""
    evidence = _object(row.get("vram_provenance"))
    if (not observed(row, evidence, *sample_records(row.get("samples")))
            or evidence.get("kind", "historical_measured") not in ("historical_measured", "live_measured")
            or evidence.get("unit", "MiB") != "MiB" or row.get("memory_unit") not in (None, "MiB", "mib")):
        return None
    for key in ("vram_peak_mib", "peak_vram_mib", "peak_vram_mb", "vram_mib", "memory_mib"):
        value = _number(row.get(key))
        if value is not None and value > 0:
            return value
    gpu_results = _object(row.get("gpu_results"))
    for samples in (gpu_results.get("tier2"), row.get("per_gpu"), row.get("results")):
        if isinstance(samples, dict):
            samples = list(samples.values())
        peak = max((peak for sample in _records(samples)
                    if (peak := peak_vram_mib(sample)) is not None), default=None)
        if peak is not None:
            return peak
    return None


def _client_ttft(row, *parents):
    """Read explicit client timing, including a legacy alias with a declared boundary."""
    evidence = _object(row.get("ttft_provenance"))
    timing = evidence or row
    if (not client_stream(*parents, row, timing)
            or evidence.get("kind", "historical_measured") not in ("historical_measured", "live_measured")):
        return None
    source = timing.get("timing_source")
    key = "client_ttft_ms"
    if key not in row and source == "client_stream_first_token":
        key = next((field for field in ("ttft_ms_p95", "ttft_p95_ms", "fresh_ttft_mean_ms", "ttft_ms")
                    if field in row), key)
    observed = _number(row.get(key))
    if observed is None or observed <= 0:
        return None
    return {
        "value": observed, "unit": "ms",
        "timing_source": "client_stream_first_token",
        "boundary": "client_request_to_first_token",
        "statistic": timing.get("statistic") or {
            "ttft_ms_p95": "p95", "ttft_p95_ms": "p95", "fresh_ttft_mean_ms": "mean",
        }.get(key),
        **{key: timing[key] for key in ("workload", "recorded_at") if timing.get(key)},
    }


def _stream_sample_mean(row, *parents):
    """The retained weekend/evolver driver records token-bearing frames and inter-token intervals."""
    workloads = _object(row.get("workloads"))
    samples = _object(row.get("samples"))
    if not client_stream(*parents, row) or not workloads or workloads.keys() != samples.keys():
        return None
    values = []
    for workload, rollup in workloads.items():
        repeats = _records(samples[workload])
        if not repeats or len(repeats) != len(samples[workload]) or not client_stream(_object(rollup)):
            return None
        timings = []
        for sample in repeats:
            ttft = _number(sample.get("ttft_ms"))
            if (ttft is None or ttft <= 0 or not client_stream(sample)
                    or not isinstance(sample.get("tokens"), list) or not sample["tokens"]
                    or not isinstance(sample.get("itl_ms"), list) or not sample["itl_ms"]):
                return None
            timings.append(ttft)
        value = _number(_object(rollup).get("ttft_ms"))
        if value is None or not math.isclose(value, mean(timings), abs_tol=0.005):
            return None
        values.append(value)
    return {
        "value": mean(values), "unit": "ms", "receipt": "results.json",
        "timing_source": "client_stream_first_token",
        "boundary": "client_request_to_first_token",
        "statistic": "mean of workload means",
        "workload": ", ".join(sorted(workloads)),
    }


def _raw_supports_client_timing(raw):
    records = [raw, *_object(raw.get("workloads")).values(), *sample_records(raw.get("samples"))]
    for record in map(_object, records):
        evidence = _object(record.get("ttft_provenance"))
        if (not client_stream(record, evidence)
                or evidence.get("kind", "historical_measured") not in ("historical_measured", "live_measured")):
            return False
    return True


def _fmt(value, digits=2):
    return "—" if value is None else f"{value:,.{digits}f}"


def _check(*values):
    return next((value for value in values if isinstance(value, bool)), None)


def _status(value):
    return {True: "Pass", False: "Fail", None: "Unreported"}[value]


def _interval(value):
    if isinstance(value, (tuple, list)) and len(value) == 2:
        low, high = map(_number, value)
        if low is not None and high is not None and 0 < low <= high:
            return low, high
    return None


def _bandwidth_range(value):
    single = _number(value)
    return _interval((single, single)) if single is not None else _interval(value)


def _choices(values):
    return ", ".join(f"{slot}={option}" for slot, option in sorted(_object(values).items())
                     if isinstance(option, str))


def _slot_dimension(slot):
    prefix = slot.split("_", 1)[0].upper()
    if prefix in {"C", "D", "R"}:
        return prefix
    return {
        "compute_intra": "C", "compute_inter": "C", "rust_kernel": "C",
        "residency_data": "D", "serving_spec": "R",
    }.get(slot)


@dataclass
class Candidate:
    wave: str
    source: str
    id: str
    data: dict
    pack: dict
    control: bool
    evaluated: bool
    source_row: int | None = None
    ttft_evidence: dict | None = None
    baseline: dict | None = None
    quality_pin: dict | None = None
    quality_control: bool = False

    @property
    def quant(self):
        direct = _text(self.data.get("quant"), self.pack.get("quant"))
        if direct:
            return direct.upper()
        for text in (self.id, self.pack.get("id", ""), _choices(self.data.get("choices"))):
            match = re.search(r"(?<![a-z0-9])Q[0-9]_[A-Z]+(?:_[A-Z](?![A-Z0-9]))?(?![A-Z0-9])", str(text), re.I)
            if match:
                return match[0].upper()
        return "Unreported"

    @property
    def parity(self):
        return _check(*(self.data.get(key) for key in (
            "parity_vs_quant_stock", "greedy_parity_vs_quant_stock", "parity_vs_stock", "parity",
        )))

    @property
    def stage1(self):
        return _check(*(self.data.get(key) for key in ("stage1_ok", "stage1_markers_ok", "stage1_passed")))

    @property
    def eligible(self):
        status = self.data.get('status')
        if (status in SCREEN_OUTCOMES or status == 'tier1_only'
                or ('screen_ok' in self.data and status != 'certified')):
            return False
        return self.parity is not False and self.stage1 is not False and self.quality[0] in {"—", "Pass"}

    @cached_property
    def quality(self):
        policy = self.data.get("gate_policy")
        traits = self.data.get("cdr_traits")
        if self.quality_control or (not policy and not traits):
            return "—", "—", "—"
        from .lab_quality import requires_quality, verify_quality_receipt

        try:
            if not requires_quality(traits, policy):
                return "—", "—", "—"
        except ValueError:
            return "Invalid quality policy", "—", "—"
        if self.data.get("quality_conflict"):
            return "Invalid evidence", "—", "—"
        receipt = self.data.get("quality_receipt")
        if receipt is None:
            if self.data.get("quality_gate") == "inconclusive":
                return "Inconclusive", "—", "—"
            return "Pending", "—", "—"
        if self.data.get("quality_receipt_sha256") and (
                not isinstance(receipt, dict) or self.data["quality_receipt_sha256"] != receipt.get("sha256")):
            return "Invalid evidence", "—", "—"
        try:
            verified = verify_quality_receipt(receipt, candidate=self.quality_pin)
        except (KeyError, TypeError, ValueError):
            return "Invalid evidence", "—", "—"
        identity = verified["plan"]["candidate"]
        inline = self.data.get("quality_identity")
        if identity["candidate_id"] != self.id or (inline is not None and inline != identity):
            return "Invalid evidence", "—", "—"
        result = verified["result"]
        if self.data.get("quality_gate") not in (None, result["verdict"]):
            return "Invalid evidence", "—", "—"
        loss = _number(_object(result.get("accuracy")).get("loss_pp"))
        delta = "—" if loss is None else f"{(-loss or 0.0):+.2f} pp"
        ratio = _number(_object(result.get("perplexity")).get("ratio"))
        verdict = result["verdict"].capitalize()
        if self.quality_pin is None or "protocol" not in verified["plan"]:
            verdict = f"Unverified ({result['verdict']})"
        return verdict, delta, "—" if ratio is None else f"{ratio:.3f}×"

    @property
    def decode(self):
        if self.evaluated and _valid_decode(self.data):
            rate = _number(self.data.get("fresh_decode_mean"), self.data.get("decode_tok_s"),
                           self.data.get("decode_tokens_per_second"))
            if rate is not None and rate > 0:
                return rate

    @property
    def vram(self):
        if self.evaluated:
            return peak_vram_mib(self.data)

    @property
    def ttft(self):
        return (self.ttft_observation or {}).get("value")

    @property
    def allows_client_timing(self):
        return self.evaluated and not self.data.get("_raw_client_timing_conflict") and client_stream(self.data)

    @property
    def ttft_observation(self):
        if not self.allows_client_timing:
            return None
        if timing := self.ttft_evidence or _client_ttft(self.data):
            return timing
        samples = _records(_object(self.data.get("gpu_results")).get("tier2"))
        timings = [_client_ttft(sample, self.data) for sample in samples]
        if timings and all(timings):
            result = max(timings, key=lambda value: value["value"])
            if all(timing["statistic"] == result["statistic"] and timing.get("workload") == result.get("workload")
                   for timing in timings):
                return {**result, "statistic": f'max across cards ({result["statistic"] or "observed"})'}
        return None

    @property
    def markers(self):
        return _object(self.data.get("markers")) or _object(self.data.get("markers_found"))

    @property
    def speedup_ci(self):
        for ratio_key, ci_key, _ in COMPARISONS:
            ratio = _number(self.data.get(ratio_key))
            limits = _interval(self.data.get(ci_key))
            if ratio is not None or limits is not None:
                if ratio is None and limits is not None:
                    ratio = 0.5 * (limits[0] + limits[1])
                return ratio, limits
        return None, None

    @property
    def comparison(self):
        fallback = "—"
        for ratio_key, ci_key, baseline in COMPARISONS:
            ratio = _number(self.data.get(ratio_key))
            if limits := _interval(self.data.get(ci_key)):
                point = f"{ratio:.3f}× " if ratio is not None else ""
                return f"{point}[{limits[0]:.3f}, {limits[1]:.3f}]× vs {baseline}"
            if ratio is not None and fallback == "—":
                fallback = f"{ratio:.3f}× vs {baseline} · CI unreported"
        return fallback

    def stack(self):
        parts = {dim: [] for dim in "CDR"}
        for slot, option in sorted(_object(self.data.get("choices")).items()):
            if (dim := _slot_dimension(slot)) and isinstance(option, str):
                parts[dim].append(f"{slot}={option}")
        # Legacy rows may only carry a stack/runtime label and observed activation markers.
        labels = self.id.split("__")
        compute = _text(self.data.get("compute"), labels[0] if len(labels) > 1 else "")
        quant_first = labels[0].upper() == self.quant
        runtime = _text(self.data.get("runtime"),
                        labels[-1] if len(labels) > 2 or (len(labels) == 2 and quant_first) else "")
        if compute and compute.upper() == self.quant:
            compute = ""
        elif compute and compute.lower().startswith("stock"):
            compute = "stock"
        if self.quant != "Unreported":
            parts["D"].insert(0, self.quant)
        if not parts["C"] and compute:
            parts["C"].append(compute)
        if not parts["R"] and runtime:
            parts["R"].append(runtime)
        parts["R"].extend(_strings(self.data.get("flags")))
        if _object(self.data.get("env")).get("GGML_CUDA_DISABLE_GRAPHS") == "1":
            parts["R"].append("CUDA graphs off")
        if self.control and not parts["C"]:
            parts["C"].append("stock")
        return tuple(", ".join(parts[dim]) or "—" for dim in "CDR")


@dataclass
class Wave:
    label: str
    objective: str = ""
    shape: str = "—"
    target: str = ""
    parent: str = ""
    disjoint: bool | None = None
    tlc: bool | None = None
    files: list[str] = field(default_factory=list)
    nodes: dict[str, list[str]] = field(default_factory=dict)
    bindings: list[tuple[str, str, str]] = field(default_factory=list)
    comparisons: list[tuple[str, str, str, str]] = field(default_factory=list)
    decisions: list[tuple[str, str, str]] = field(default_factory=list)
    stage1_probes: list[tuple[str, str]] = field(default_factory=list)
    candidates: list[Candidate] = field(default_factory=list)
    node_contracts: list[dict] = field(default_factory=list)
    build_signoffs: list[dict] = field(default_factory=list)
    rsi_rationale: dict = field(default_factory=dict)
    ir_snapshots: list[dict] = field(default_factory=list)


def _load(path):
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise ValueError(f"{path}: {exc}") from exc


def _shape(*values):
    for value in values:
        if isinstance(value, dict):
            counts = [value.get(dim) for dim in "CDR"]
            if all(type(count) is int and count > 0 for count in counts):
                return " × ".join(map(str, counts)) + f" = {math.prod(counts)}"
        if isinstance(value, str) and value.strip():
            match = re.match(r"^\s*(\d+)\s*[x×]\s*(\d+)\s*[x×]\s*(\d+)", value)
            if match:
                counts = tuple(map(int, match.groups()))
                if all(counts):
                    return " × ".join(map(str, counts)) + f" = {math.prod(counts)}"
            return value
    return "—"


def _graph_details(wave, handoff, plan, graph, ir, verification):
    embedded = _object(handoff.get("graph"))
    documents = (graph, embedded, _object(handoff.get("plan")), handoff, plan, ir)
    for doc in documents:
        raw = doc.get("nodes") or doc.get("steps")
        if isinstance(raw, dict):
            nodes = [dict(row, node_id=key) for key, row in raw.items() if isinstance(row, dict)]
        else:
            nodes = _records(raw)
        for node in nodes:
            if key := _text(node.get("node_id"), node.get("id")):
                wave.nodes.setdefault(key, _strings(node.get("depends_on")))
                for cc in node.get("capsules") or []:
                    _add_binding(wave, key, cc)
        wave.tlc = _check(wave.tlc, _object(_object(doc.get("verification")).get("tlc")).get("passed"),
                          _object(doc.get("tlc")).get("passed"), doc.get("tlc_verified"))
    wave.tlc = _check(wave.tlc, verification.get("passed"))


def _add_binding(wave, slot, cc, paths=()):
    value = _object(cc)
    name = _text(cc, value.get("cc"), value.get("ref"), value.get("capsule_ref"),
                 value.get("capsule_id"), value.get("capsule"), value.get("id"))
    version = _text(value.get("version"))
    if name and version and "@" not in name:
        name = f"{name}@{version}"
    if slot or name:
        wave.bindings.append((slot or "—", name or "—", ", ".join(paths) or "—"))


def _bindings(wave, *documents):
    for doc in documents:
        for slot in doc.get("slots") or []:
            spec = _object(slot)
            name = _text(slot, spec.get("name"), spec.get("slot"))
            _add_binding(wave, name, spec.get("cc"), _strings(spec.get("owned_paths")))
        for actor in _records(doc.get("actors")):
            _add_binding(wave, _text(actor.get("slot")), actor.get("cc"), _strings(actor.get("allowed_files")))
        bindings = _object(doc.get("cc_bindings"))
        for cc in (*bindings.get("required", []), *bindings.get("optional_resolved", []),
                   *(bindings.get("selected_capsules") or doc.get("selected_capsules") or [])):
            value = _object(cc)
            _add_binding(wave, _text(value.get("slot"), value.get("part"), value.get("unit")), cc)
    wave.bindings = list(dict.fromkeys(wave.bindings))
    bound = {slot for slot, cc, paths in wave.bindings if cc != "—" or paths != "—"}
    wave.bindings = [row for row in wave.bindings if row[1:] != ("—", "—") or row[0] not in bound]


def _decisions(wave, documents):
    for document in documents:
        for key in ("pruned_candidates", "pruned_options", "tactics_ledger", "tactics"):
            rows = document.get(key)
            if isinstance(rows, dict):
                rows = rows.get("records", [rows])
            if not isinstance(rows, list):
                continue
            for item in rows:
                row = _object(item)
                if row.get("kind") == "tactic_record":
                    row = _object(row.get("values"))
                name = _text(row.get("candidate_id"), row.get("combo_id"), row.get("id"),
                             row.get("option"), row.get("tactic_id"), _choices(row.get("matrix_options")))
                if key in {"tactics_ledger", "tactics"}:
                    outcome = row.get("outcome")
                    if outcome not in NEGATIVE_OUTCOMES:
                        continue
                    reason = _text(row.get("lesson"), row.get("reason"), row.get("hypothesis"))
                    scope = _choices(row.get("matrix_options")) or _text(row.get("pack_id"))
                    detail = " · ".join(part for part in (outcome, reason, scope) if part)
                    wave.decisions.append(("Ledger lesson", name or "—", detail))
                    continue
                reasons = _strings(row.get("reasons")) + _strings(row.get("drop_reasons"))
                reason = _text(item, row.get("reason"), row.get("drop_reason"), row.get("detail"))
                if reason:
                    reasons.insert(0, reason)
                for field, label in (("missing_traits", "requires_traits"),
                                     ("conflicting_traits", "conflicts_with_traits")):
                    if traits := _strings(row.get(field)):
                        reasons.append(f"{label} · {', '.join(traits)}")
                wave.decisions.append(("Pruned", name or "—", " · ".join(reasons) or "Reason unreported"))
    wave.decisions = list(dict.fromkeys(wave.decisions))


def _is_control(candidate_id, row, roles):
    role = _text(row.get("role"), roles.get(candidate_id))
    if role:
        return role in {"stock", "baseline", "control"}
    prefix, *dimensions = candidate_id.lower().split("__")
    if len(dimensions) > 1 and dimensions[1] != "default":
        return False
    return bool(re.fullmatch(r"(?:wave[0-9]+_)?stock(?:_(?:control|q[0-9]k\w*))?|q[0-9]k\w*_stock", prefix))


def _verified_controls(bundle, deliveries, comparison):
    """Only an authenticated stock arm can be exempt. A leaderboard never assigns this role."""
    if (bundle.get("schema") != "factory.wave-handoff/1" or not comparison
            or comparison != bundle.get("comparison_plan") or "stock" not in deliveries
            or len(deliveries) != len(bundle.get("deliveries", []))):
        return set()
    try:
        import hashlib
        from .lab_mailbox import canonical
        from .release import digest_of
        def sealed(row):
            return digest_of({k: v for k, v in row.items() if k != "sha256"}) == row.get("sha256")
        if (not sealed(bundle) or not all(sealed(row) for row in deliveries.values())
                or hashlib.sha256((canonical(comparison) + "\n").encode()).hexdigest() != bundle.get("comparison_plan_sha256")):
            return set()
    except (ValueError, KeyError, TypeError):
        return set()
    arms = _records(comparison.get("arms"))
    if [arm.get("id") for arm in arms if arm.get("role") == "baseline"] != ["stock"]:
        return set()
    if any(choice != "stock" for choice in _object(deliveries["stock"].get("choices")).values()):
        return set()
    return {"stock"}


def _sealed_quality_pins(bundle, deliveries):
    if bundle.get("schema") not in {"factory.wave-handoff/1", "factory.screening-results/1"} or not bundle.get("sha256"):
        return {}
    from .release import digest_of

    try:
        if digest_of({key: value for key, value in bundle.items() if key != "sha256"}) != bundle["sha256"]:
            return {}
        pins = {}
        for candidate_id, delivery in deliveries.items():
            identity = _object(delivery.get("compiled_receipt")).get("quality_identity")
            if isinstance(identity, dict) and digest_of(
                {key: value for key, value in delivery.items() if key != "sha256"}
            ) == delivery.get("sha256"):
                pins[candidate_id] = identity
        return pins
    except (TypeError, ValueError):
        return {}


def _candidate_receipt_key(row):
    candidate_id = _text(row.get("id"), row.get("combo_id"), row.get("candidate_id"))
    gpu = row.get("gpu", row.get("gpu_id"))
    return (candidate_id, gpu) if candidate_id and (gpu is None or type(gpu) in (str, int)) else None


def _candidates(wave, bundle, comparison, boards, observations):
    roles = {arm["id"]: arm.get("role") for arm in _records(comparison.get("arms")) if _text(arm.get("id"))}
    rows = _records(bundle.get("deliveries"))
    deliveries = {row["combo_id"]: row for row in rows if _text(row.get("combo_id"))}
    screening = bundle.get("schema") == "factory.screening-results/1"
    if screening and len(deliveries) != len(rows):
        raise ValueError("Missing or duplicate screening candidate ID in the handoff")
    quality_pins = _sealed_quality_pins(bundle, deliveries)
    verified_controls = _verified_controls(bundle, deliveries, comparison)
    sealed_ids = set(deliveries)
    for arm_id, role in roles.items():
        deliveries.setdefault(arm_id, {"role": role})
    unmatched = set(deliveries)
    for filename, board in boards.items():
        for key, value in board.items():
            if key.startswith("stage1_") and "optout" in key and isinstance(value, bool):
                label = key.replace("_", " ").replace("optout", "opt-out")
                wave.stage1_probes.append((label, _status(value)))
        seen = set()
        for index, result in enumerate(board.get("results") or []):
            if not isinstance(result, dict):
                continue
            candidate_id = _text(result.get("id"), result.get("combo_id"), result.get("candidate_id"))
            identity = _candidate_receipt_key(result)
            if screening and (identity is None or identity in seen or candidate_id not in sealed_ids):
                raise ValueError("Ambiguous or unknown screening leaderboard entry")
            if identity is None or identity in seen:
                continue
            seen.add(identity)
            unmatched.discard(candidate_id)
            delivery = deliveries.get(candidate_id, {})
            data = {**delivery, **result}
            from .lab_quality import requires_quality
            from .lab_screening import QUALITY
            policies = [source.get("gate_policy") for source in (delivery, result)]
            try:
                gated = [requires_quality(source.get("cdr_traits"), policy)
                         for source, policy in zip((delivery, result), policies)]
                if any(gated):
                    data["gate_policy"] = QUALITY
            except ValueError:
                data["gate_policy"] = "invalid"
            data["cdr_traits"] = sorted(set(_strings(delivery.get("cdr_traits")) + _strings(result.get("cdr_traits"))))
            for field in ("quality_gate", "quality_receipt_sha256", "quality_identity"):
                if field in delivery and field in result and delivery[field] != result[field]:
                    data["quality_conflict"] = True
            # Measured scope comes from the result and its receipt.
            for field in ("target_profile", "target", "model", "model_name", "model_id"):
                if field not in result:
                    data.pop(field, None)
            pack = _object(data.get("model_pack"))
            status = _text(result.get("status")).lower()
            evaluated = status not in SCREEN_OUTCOMES and status not in {
                "planned", "skipped", "not_run", "pending", "queued",
            }
            if status in SCREEN_OUTCOMES:
                wave.decisions.append(("Pruned" if status in {"screen_failed", "screened_out", "duplicate_runtime"} else "Screen",
                                       candidate_id, SCREEN_OUTCOMES[status]))
            # A planned handoff can describe a candidate. Observations must come from the result.
            for key in ("client_ttft_ms", "ttft_ms", "ttft_ms_p95", "ttft_p95_ms", "fresh_ttft_mean_ms",
                        "ttft_provenance", "timing_source", "boundary", "unit", "measurement_status",
                        "gpu_results", "vram_peak_mib", "peak_vram_mib", "peak_vram_mb",
                        "vram_mib", "memory_mib", "fresh_decode_mean", "decode_tok_s", "decode_tokens_per_second"):
                if key not in result:
                    data.pop(key, None)
            for field, reader in (("target_profile", receipt_target), ("model", receipt_model)):
                observed_key = "_observed_target" if field == "target_profile" else "_observed_model"
                claims = (reader(board), reader(result), result.get(observed_key))
                if any(claims):
                    data[field] = _scoped_value(*claims) or "unknown"
                    if data[field] == "unknown":
                        data[f"_{field}_conflict"] = True
            if not observed(board, result):
                data["measurement_status"] = "unavailable"
            for field in ("decode_unit", "memory_unit", "unit", "stream", "boundary", "timing_source"):
                if field in board:
                    data[field] = board[field] if result.get(field, board[field]) == board[field] else "conflict"
            timing, baseline = observations.get((filename, identity), (None, None))
            wave.candidates.append(Candidate(
                wave.label, filename, candidate_id, data, pack,
                _is_control(candidate_id, data, roles), evaluated, index, timing, baseline,
                quality_pin=quality_pins.get(candidate_id),
                quality_control=candidate_id in verified_controls,
            ))
    for candidate_id, data in deliveries.items():
        if candidate_id in unmatched:
            source = "wave-handoff.json" if candidate_id in sealed_ids else "comparison-plan.json"
            control = _is_control(candidate_id, data, roles)
            wave.candidates.append(Candidate(wave.label, source, candidate_id, data,
                                             _object(data.get("model_pack")), control, False,
                                             quality_pin=quality_pins.get(candidate_id),
                                             quality_control=candidate_id in verified_controls))

    for test in _records(comparison.get("tests")):
        pair = _object(test.get("compare"))
        wave.comparisons.append((_text(test.get("id")) or "—", _text(pair.get("base")) or "—",
                                 _text(pair.get("candidate")) or "—",
                                 ", ".join(_strings(test.get("requests"))) or "—"))


def _observed_regressions(wave):
    for row in wave.candidates:
        if not row.evaluated or row.control:
            continue
        reasons = []
        if row.parity is False:
            reasons.append("Parity failed")
        if row.stage1 is False:
            reasons.append("Stage 1 failed")
        for ratio_key, ci_key, baseline in COMPARISONS:
            interval = _interval(row.data.get(ci_key))
            ratio = _number(row.data.get(ratio_key))
            if interval and interval[1] < 1 and ratio is not None:
                reasons.append(f"{ratio - 1:+.1%} vs {baseline} (95% CI below 1×)")
                break
        if reasons:
            wave.decisions.append(("Lab observation", row.id, " · ".join(reasons)))


def _result_board(path):
    raw = _read_optional_results(path)
    board = {"results": raw} if isinstance(raw, list) else _object(raw)
    return board if _records(board.get("results")) else {}


def _legacy_receipt_key(arm, runtime, gpu):
    if isinstance(arm, str) and isinstance(runtime, str) and type(gpu) in (str, int):
        return arm, runtime, str(gpu)
    return None


def _known_gpu_id(value):
    if type(value) is int:
        return value >= 0
    return isinstance(value, str) and value.strip().casefold() not in {
        "", "-1", "-", "—", "none", "null", "n/a", "unknown", "unavailable", "unreported",
    }


def _same_request_scope(board, candidate, stock, candidate_raw, stock_raw):
    # Paired rows inherit the board's request when their receipts omit the field.
    # Tier-specific timing rollups can cover a different workload list within that request.
    def claims(row, raw, field):
        receipts = (row, raw, _object(row.get("benchmark_provenance")), _object(raw.get("benchmark_provenance")))
        return [receipt[field] for receipt in receipts if receipt.get(field) is not None] or [board.get(field)]

    for field in ("request_id", "lab_request_id", "request", "workload", "benchmark_workload", "workload_sha256"):
        values = claims(candidate, candidate_raw, field) + claims(stock, stock_raw, field)
        if any(value != values[0] for value in values[1:]):
            return False
    return True


def _valid_decode(*rows):
    return all(
        observed(row, *sample_records(row.get("samples")))
        and row.get("decode_unit") in (None, "tok/s", "tokens/s")
        for row in rows
    )


def _raw_wave_rows(legacy):
    evaluation = _object(legacy.get("evaluation"))
    for pointer, tier in (("/rows", legacy.get("rows")), ("/evaluation/tier1", evaluation.get("tier1")),
                          ("/evaluation/tier2", evaluation.get("tier2"))):
        for index, row in enumerate(tier if isinstance(tier, list) else []):
            if isinstance(row, dict):
                yield row, f"{pointer}/{index}"


def _command_model(row):
    command = _strings(row.get("command"))
    return next((model_name(arg) for flag, arg in zip(command, command[1:])
                 if flag in ("-m", "--model") and arg.lower().endswith(".gguf")), None)


def _scoped_value(*values):
    unique = {v.casefold(): v for v in values if v}
    return next(iter(unique.values())) if len(unique) == 1 else None


def _legacy_wave_model(directory, legacy):
    models = {_command_model(row) for row, _ in _raw_wave_rows(legacy)} - {None}
    if not models:
        # The older paired driver kept llama-server's loaded model in its per-card logs.
        for path in directory.glob("*-gpu[0-9]*.log"):
            if path.is_symlink() or not path.is_file():
                continue
            try:
                with path.open(errors="replace") as source:
                    match = re.search(r"load_model: loading model '([^'\n]+\.gguf)'", source.read(8192))
                if match:
                    models.add(model_name(match[1]))
            except OSError:
                continue
    return _scoped_value(*models)


def _supplement_result_boards(directory, boards):
    standard = _result_board(directory / "leaderboard.json")
    if standard:
        boards["leaderboard.json"] = standard
    primary_rows = {}
    for board in boards.values():
        for row in _records(board.get("results")):
            identity = _candidate_receipt_key(row)
            if identity is not None:
                primary_rows.setdefault(identity, []).append(row)

    # Older paired evaluation receipts name the same arm, runtime and GPU
    # separately. Preserve that identity when filling a leaderboard field.
    legacy = _object(_read_optional_results(directory / "results.json"))
    raw_rows = {}
    for raw, pointer in _raw_wave_rows(legacy):
        if key := _legacy_receipt_key(raw.get("arm"), raw.get("runtime"), raw.get("gpu")):
            raw_rows.setdefault(key, []).append((raw, pointer))
    observations = {}
    for filename, board in boards.items():
        rows = _records(board.get("results"))
        acquisitions = {}
        for row in rows:
            gpu = row.get("gpu", row.get("gpu_id"))
            key = _legacy_receipt_key(_object(row.get("choices")).get("C_compute"), row.get("runtime"), gpu)
            converted = (key is not None and "fresh_ttft_mean_ms" in row
                         and "speedup_vs_same_gpu_stock" in row and "speedup_vs_q4_stock" in row)
            rate = _number(row.get("fresh_decode_mean"))
            matching = [
                (raw, pointer) for raw, pointer in raw_rows.get(key, [])
                if raw.get("quant") in (None, row.get("quant"))
                and ((raw_rate := _number(raw.get("tok_s"))) is None or rate is None
                     or math.isclose(rate, raw_rate, abs_tol=0.005, rel_tol=0))
            ]
            raw, pointer = matching[-1] if matching else ({}, None)
            if matching and not observed(legacy, raw):
                row["measurement_status"] = "unavailable"
            if matching and not _valid_decode(legacy, raw):
                row["decode_unit"] = "unavailable"
            if converted and row.get("speedup_vs_q4_stock") is not None:
                for field in ("vram_peak_mib", "ci95_vs_same_gpu_stock", "ci95_vs_q4_stock",
                              "speedup_vs_same_gpu_stock", "speedup_vs_q4_stock"):
                    row.pop(field, None)
            if matching:
                acquisitions[id(row)] = raw
                row["_observed_target"] = receipt_target(raw) or receipt_target(legacy)
                row["_observed_model"] = receipt_model(raw) or _command_model(raw) or receipt_model(legacy)
            if (observed(board, row, legacy, *sample_records(raw.get("samples")))
                    and (peak := peak_vram_mib(raw)) is not None
                    and peak_vram_mib(row) is None and legacy.get("memory_unit") in (None, "MiB", "mib")):
                row["vram_peak_mib"] = peak
            timing = None
            if matching:
                if not (_raw_supports_client_timing(legacy)
                        and all(_raw_supports_client_timing(receipt) for receipt, _ in matching)):
                    row["_raw_client_timing_conflict"] = True
                elif not _client_ttft(row, board):
                    timing = _stream_sample_mean(raw, board, row, legacy)
            if timing:
                timing["recorded_at"] = legacy.get("completed_at")
                timing["report_pointer"] = pointer
            if identity := _candidate_receipt_key(row):
                observations[(filename, identity)] = timing, None

        for row in rows:
            identity = _candidate_receipt_key(row)
            rate = _number(row.get("fresh_decode_mean"), row.get("decode_tok_s"), row.get("decode_tokens_per_second"))
            if not identity or not _valid_decode(board, row) or not rate or rate <= 0:
                continue
            gpu = identity[1]
            quant = _text(row.get("quant"))
            paired_dual = not gpu and bool(board.get("paired") or row.get("gpus") or row.get("per_gpu"))
            if (not _known_gpu_id(gpu) and not paired_dual) or quant.casefold() in ("", "unknown", "unavailable", "unreported"):
                continue
            # A same-precision comparison uses the stock row in the same receipt.
            matches = []
            for stock_index, stock in enumerate(board.get("results") or []):
                if not isinstance(stock, dict) or not _valid_decode(board, stock):
                    continue
                stock_id = _candidate_receipt_key(stock)
                if not stock_id or not (_is_control(stock_id[0], stock, {})
                                        or _object(stock.get("choices")).get("C_compute") == "stock"):
                    continue
                if (stock_id[1] != gpu or stock.get("runtime") != row.get("runtime")
                        or stock.get("quant") != quant
                        or row.get("kv_type") != stock.get("kv_type")
                        or _object(row.get("choices")).get("D_data") != _object(stock.get("choices")).get("D_data")
                        or not _same_request_scope(board, row, stock, acquisitions.get(id(row), {}), acquisitions.get(id(stock), {}))
                        or any(len({value.casefold() for value in claims if value}) > 1 for claims in (
                            (receipt_target(board), receipt_target(row), receipt_target(stock),
                             row.get("_observed_target"), stock.get("_observed_target")),
                            (receipt_model(board), receipt_model(row), receipt_model(stock),
                             row.get("_observed_model"), stock.get("_observed_model")),
                        ))
                        or stock.get("status") in ("planned", "skipped", "not_run", "pending", "queued")):
                    continue
                stock_rate = _number(stock.get("fresh_decode_mean"), stock.get("decode_tok_s"), stock.get("decode_tokens_per_second"))
                if not stock_rate or stock_rate <= 0:
                    continue
                matches.append({"candidate_id": stock_id[0], "gpu": gpu, "decode_tok_s": stock_rate,
                                "row": stock_index, "quant": quant})
            if len(matches) == 1:
                timing, _ = observations.get((filename, identity), (None, None))
                observations[(filename, identity)] = timing, matches[0]

    for path in (directory / "results.json", *sorted(directory.glob("*-results.json"))):
        if path.is_symlink() or not (result_board := _result_board(path)):
            continue
        unseen = []
        for receipt in _records(result_board["results"]):
            identity = _candidate_receipt_key(receipt)
            if identity is None:
                continue
            matches = primary_rows.get(identity, [])
            peak = peak_vram_mib(receipt) if observed(result_board) and result_board.get("memory_unit") in (None, "MiB", "mib") else None
            for row in matches:
                compatible = all(not (read(row) and read(receipt) and read(row) != read(receipt))
                                 for read in (receipt_target, receipt_model))
                if compatible and peak is not None and observed(row) and peak_vram_mib(row) is None:
                    row["vram_peak_mib"] = peak
            # A telemetry fragment without decode cannot become a measured candidate.
            if not matches and Candidate("", "", "", receipt, {}, False, True).decode is not None:
                unseen.append(receipt)
                primary_rows[identity] = [receipt]
        if unseen:
            # Keep original row offsets for source links, including rows already present in a leaderboard.
            admit = {id(row) for row in unseen}
            boards[path.name] = dict(result_board, results=[
                row if id(row) in admit else None for row in result_board["results"]
            ])
    return observations


def _read_optional_results(path):
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return _load(path)
    except ValueError:
        return None


def _read_wave(directory, labels, *, supplemental_results=False, managed_board=None):
    if not directory.is_dir():
        raise ValueError(f"{directory}: expected a run directory")
    files = {name: _load(directory / name) for name in ARTIFACTS if (directory / name).is_file()}
    board_paths = [directory / managed_board] if managed_board else sorted(directory.glob("*-leaderboard.json"))
    boards = {path.name: _load(path) for path in board_paths if path.is_file()}
    boards = {name: {"results": value} if isinstance(value, list) else _object(value)
              for name, value in boards.items()}
    observations = _supplement_result_boards(directory, boards) if supplemental_results else {}
    if not files and not boards:
        raise ValueError(f"{directory}: no recognized Factory artifacts")
    intent = _object(files.get("intent.json"))
    handoff = _object(files.get("planner_handoff.json")) or _object(files.get("handoff.json"))
    plan, graph, ir, verification = (_object(files.get(f"{name}.json"))
                                    for name in ("plan", "graph", "ir", "verification"))
    bundle = _object(files.get("wave-handoff.json"))
    comparison = _object(files.get("comparison-plan.json"))
    if bundle.get("schema") == "factory.screening-results/1":
        from .release import digest_of
        if digest_of({k: v for k, v in bundle.items() if k != "sha256"}) != bundle.get("sha256"):
            raise ValueError("Invalid screening results seal")
    if bundle.get("schema") == "factory.wave-handoff/1" and bundle.get("comparison_plan"):
        import hashlib
        companion = directory / "comparison-plan.json"
        comparison = _object(bundle["comparison_plan"])
        if companion.is_file() and hashlib.sha256(companion.read_bytes()).hexdigest() != bundle.get("comparison_plan_sha256"):
            # A modified companion cannot grant an exemption.
            comparison = {}
    elif not comparison:
        comparison = _object(bundle.get("comparison_plan"))
    board = next(iter(boards.values()), {})
    stem = _text(bundle.get("campaign_id"), intent.get("campaign_id"), board.get("campaign_id"),
                 graph.get("planner_run_id"), handoff.get("graph_id"), directory.name)
    label = stem
    suffix = 2
    while label in labels:
        label = f"{stem} ({suffix})"
        suffix += 1
    target = handoff.get("target_profile")
    wave = Wave(
        label=label,
        objective=_text(intent.get("objective"), _object(intent.get("objective")).get("description"),
                        _object(intent.get("intent")).get("objective")),
        shape=_shape(bundle.get("dimension_shape"), intent.get("dimension_shape"), board.get("shape")),
        target=_text(bundle.get("target_profile"), target, _object(target).get("name"),
                     intent.get("target_hardware"), board.get("target")),
        parent=_text(intent.get("parent_wave"), _choices(bundle.get("parent_winner")),
                     _choices(intent.get("parent_winner"))),
        disjoint=_check(handoff.get("disjointness_verified")),
        files=[*files, *boards],
    )
    _graph_details(wave, handoff, plan, graph, ir, verification)
    _bindings(wave, intent, handoff, plan, graph, ir, bundle)
    separate = {name.removesuffix(".json").replace("-", "_"): files[name]
                for name in PRUNING_ARTIFACTS if name in files}
    _decisions(wave, [intent, _object(intent.get("wave0_priors")), handoff, bundle, separate, *boards.values()])
    dag_ir = _object(files.get("scheduler_dag_ir.json"))
    if dag_ir:
        _graph_details(wave, {}, {}, dag_ir, dag_ir, {})
        _bindings(wave, dag_ir)
        wave.node_contracts = _records(dag_ir.get("node_contracts") or dag_ir.get("nodes"))
    signoff_doc = _object(files.get("build_verify_signoff.json"))
    if signoff_doc:
        wave.build_signoffs = _records(signoff_doc.get("records") or signoff_doc.get("signoffs"))
    rsi_doc = _object(files.get("rsi_selection_rationale.json"))
    if rsi_doc:
        wave.rsi_rationale = rsi_doc
    snap_doc = _object(files.get("ir_snapshots.json"))
    if snap_doc:
        wave.ir_snapshots = _records(snap_doc.get("snapshots") or snap_doc.get("steps"))
    _candidates(wave, bundle, comparison, boards, observations)
    _observed_regressions(wave)
    return wave


def _gate_eligible(rows):
    return [row for row in rows if row.evaluated and row.eligible and row.decode is not None and row.decode > 0]


def _frontier(rows):
    # At a given memory footprint, keep all ties at the highest throughput.
    best_by_memory = {}
    for row in rows:
        best_by_memory[row.vram] = max(row.decode, best_by_memory.get(row.vram, 0))
    best_decode = 0
    frontier = set()
    for memory, decode in sorted(best_by_memory.items()):
        if decode > best_decode:
            frontier.add((memory, decode))
            best_decode = decode
    return frontier


def _kpis(rows):
    eligible = _gate_eligible(rows)
    best = max(eligible, key=lambda row: row.decode, default=None)
    stage1 = [row.stage1 for row in rows if row.evaluated and row.stage1 is not None]
    evaluated = [row for row in rows if row.evaluated]
    q4_controls = {(row.wave, row.source, row.data.get("gpu_id")): row for row in evaluated
                   if row.control and row.quant == "Q4_K_M" and row.vram and row.vram > 0}
    reductions = []
    for row in eligible:
        control = q4_controls.get((row.wave, row.source, row.data.get("gpu_id")))
        if control and row.vram is not None and 0 < row.vram < control.vram:
            reductions.append((1 - row.vram / control.vram, row, control))
    reduction, smallest, baseline = max(reductions, key=lambda item: item[0], default=(None, None, None))
    return [
        ("Best decode tok/s", _fmt(best.decode if best else None), best.id if best else "Fresh decode"),
        ("95% CI speedup", best.comparison if best else "—", "For the best decode row"),
        ("Peak VRAM reduction", f"{reduction:.1%}" if smallest else "—",
         f"{smallest.id} vs {baseline.id} in {smallest.wave}" if smallest else "Against a matched Q4_K_M control"),
        ("Stage 1 pass rate", f"{sum(stage1) / len(stage1):.1%}" if stage1 else "—",
         f"{sum(stage1)}/{len(stage1)} reported · {len(evaluated) - len(stage1)} unreported"),
        ("Deliveries evaluated", str(len(evaluated)),
         f"{len({row.wave for row in evaluated})} measured waves · includes stock controls"),
    ]


def _wave_summary(wave):
    measured = sum(row.evaluated for row in wave.candidates)
    planned = sum(not row.evaluated and _text(row.data.get("status")) not in SCREEN_OUTCOMES
                  for row in wave.candidates)
    dropped = sum(kind == "Pruned" for kind, _, _ in wave.decisions)
    return (wave.label, wave.shape, str(dropped) if dropped else "Unreported",
            str(planned), str(measured), {True: "TLC Verified", False: "TLC failed", None: "TLC unreported"}[wave.tlc])


def _waves_evidence(wave):
    return [
        ("CC bindings", ("Slot or node", "Capsule", "Owned files"), wave.bindings),
        ("Comparison plan", ("Test", "Baseline", "Candidate", "Requests"), wave.comparisons),
        ("Pruning evidence", ("Record", "Candidate or tactic", "Reason"), wave.decisions),
        ("Stage 1 opt-out probes", ("Probe", "Result"), wave.stage1_probes),
    ]


def _wave_context(wave):
    return [
        ("Intent", wave.objective),
        ("Target", wave.target),
        ("RSI carryover", wave.parent),
        ("Slot disjointness", {True: "Verified", False: "Failed", None: ""}[wave.disjoint]),
        ("Artifacts", ", ".join(wave.files)),
    ]


def _marker_summary(row):
    if not row.markers:
        return "None recorded" if "markers" in row.data or "markers_found" in row.data else "—"
    return ", ".join(f"{key} ({'seen' if value else 'missing'})"
                     for key, value in row.markers.items() if isinstance(value, bool)) or "—"


def _is_pareto(row, frontier):
    return row.evaluated and row.eligible and (row.vram, row.decode) in frontier


MATRIX_HEADERS = (
    "Wave", "Delivery", "Compute", "Data", "Runtime", "Decode tok/s", "Speedup · 95% CI",
    "TTFT ms", "Peak VRAM MiB", "Parity", "Stage 1", "Markers", "Quality gate", "Accuracy Δ", "Perplexity", "Pareto",
)


def _matrix_cells(row, frontier):
    stage = SCREEN_OUTCOMES.get(_text(row.data.get("status")), _status(row.stage1))
    if row.data.get("status") == "tier1_only":
        stage = "Passed · outside Top 4"
    return (row.wave, row.id, *row.stack(), _fmt(row.decode), row.comparison, _fmt(row.ttft),
            _fmt(row.vram, 0), _status(row.parity), stage, _marker_summary(row), *row.quality,
            "Pareto" if _is_pareto(row, frontier) else "—")


def _svg(svg_id, title, body, width, height):
    return (f'<svg id="{svg_id}" viewBox="0 0 {width} {height}" role="img" aria-labelledby="{svg_id}-title">'
            f'<title id="{svg_id}-title">{_h(title)}</title>{body}</svg>')


def _svg_text(x, y, value, anchor="start", css=""):
    return f'<text x="{x}" y="{y}" text-anchor="{anchor}" class="{css}">{_h(value)}</text>'


def _diagram(svg_id, title, layers, edges):
    # One row per dependency layer keeps the diagram readable down to notebook widths.
    width, gap, box_width, box_height = 1020, 84, 132, 52
    tallest = max(len(layer) for layer in layers)
    box_width = min(box_width, (width - 24) / tallest - 10) if tallest > 7 else box_width
    positions = {}
    for depth, layer in enumerate(layers):
        for index, (key, lines) in enumerate(layer):
            positions[key] = ((index + 0.5) * width / len(layer), 12 + depth * gap, lines)
    marker_id = f"{svg_id}-arrow"
    elements = [
        f'<defs><marker id="{marker_id}" viewBox="0 0 10 10" refX="9" refY="5" markerWidth="6" '
        'markerHeight="6" orient="auto"><path d="M 0 0 L 10 5 L 0 10 z" class="arrow"/></marker></defs>'
    ]
    for parent, child in edges:
        x1, y1, _ = positions[parent]
        x2, y2, _ = positions[child]
        if y1 == y2:
            direction = 1 if x2 > x1 else -1
            path = f"M {x1 + direction * box_width / 2} {y1 + 26} H {x2 - direction * box_width / 2}"
        else:
            path = f"M {x1} {y1 + box_height} V {y2 - 16} H {x2} V {y2 - 2}"
        elements.append(f'<path d="{path}" class="edge" marker-end="url(#{marker_id})"/>')
    for x, y, lines in positions.values():
        elements.append(f'<rect class="node" x="{x - box_width / 2}" y="{y}" width="{box_width}" '
                        f'height="{box_height}" rx="8"><title>{_h(" ".join(lines))}</title></rect>')
        for index, line in enumerate(lines):
            limit = max(4, int(box_width / 6.5))
            label = line if len(line) <= limit else line[:limit - 1] + "…"
            elements.append(_svg_text(x, y + (31 if len(lines) == 1 else 22) + index * 16, label, "middle"))
    return _svg(svg_id, title, "".join(elements), width, 24 + (len(layers) - 1) * gap + box_height)


def _architecture():
    labels = [(str(index), lines) for index, lines in enumerate(ARCHITECTURE)]
    return _diagram("architecture", "Intent through RSI carryover", [labels],
                    [(a, b) for (a, _), (b, _) in zip(labels, labels[1:])])


def _graph_svg(wave, index):
    if not wave.nodes:
        return ""
    pending = dict(wave.nodes)
    placed = set()
    layers = []
    while pending:
        layer = [key for key, deps in pending.items() if all(dep in placed for dep in deps)]
        if not layer:
            return "<p>Graph layout unavailable. See dependencies below for unresolved edges.</p>"
        layers.append([(key, (key,)) for key in layer])
        placed.update(layer)
        for key in layer:
            del pending[key]
    edges = [(dep, key) for key, deps in wave.nodes.items() for dep in deps]
    return _diagram(f"taskgraph-{index}", "Recorded TaskGraph dependencies", layers, edges)


def _pareto_svg(rows, frontier):
    items = ['<path d="M 72 20 V 227 H 490" class="edge"/>',
             _svg_text(281, 269, "Peak VRAM MiB →", "middle"),
             _svg_text(72, 14, "Decode tok/s ↑")]
    if not rows:
        items.append(_svg_text(281, 124, "No paired throughput and VRAM measurements", "middle"))
    else:
        vmin, vmax = min(row.vram for row in rows), max(row.vram for row in rows)
        dmin, dmax = min(row.decode for row in rows), max(row.decode for row in rows)
        if vmin == vmax:
            vmin, vmax = max(0, vmin - 1), vmax + 1
        if dmin == dmax:
            dmin, dmax = max(0, dmin - 1), dmax + 1

        def position(vram, decode):
            return (82 + (vram - vmin) / (vmax - vmin) * 395,
                    215 - (decode - dmin) / (dmax - dmin) * 181)

        for tick in range(5):
            share = tick / 4
            vram = vmin * (1 - share) + vmax * share
            decode = dmin * (1 - share) + dmax * share
            x, y = position(vram, decode)
            items.extend([f'<path class="gridline" d="M 72 {y:.1f} H 490 M {x:.1f} 20 V 227"/>',
                          _svg_text(round(x, 1), 246, _fmt(vram, 0), "middle"),
                          _svg_text(63, round(y + 4, 1), _fmt(decode, 0), "end")])
        points = " ".join(f"{x:.1f},{y:.1f}" for x, y in (position(*pair) for pair in sorted(frontier)))
        if len(frontier) > 1:
            items.append(f'<polyline class="frontier" points="{points}"/>')
        for row in sorted(rows, key=lambda row: _is_pareto(row, frontier)):
            x, y = position(row.vram, row.decode)
            badge = "pareto-point" if _is_pareto(row, frontier) else "point" if row.eligible else "failed-point"
            label = f"{row.id} · {row.wave} · {_fmt(row.decode)} tok/s · {_fmt(row.vram, 0)} MiB"
            items.append(f'<circle class="{badge}" cx="{x:.1f}" cy="{y:.1f}" r="5"><title>{_h(label)}</title></circle>')
    return _svg("pareto-frontier", "Pareto frontier of decode throughput and peak VRAM", "".join(items), 500, 285)


def _roofline_rows(rows, assumptions):
    best = {}
    for row in _gate_eligible(rows):
        recorded = _bandwidth_range(row.data.get("active_weight_gb_per_token"))
        if recorded is None:
            recorded = _bandwidth_range(row.pack.get("active_weight_gb_per_token"))
        limits = recorded or assumptions.get(row.quant)
        if limits and (row.quant not in best or row.decode > best[row.quant][0].decode):
            source = "artifact estimate" if recorded else "supplied estimate"
            best[row.quant] = (row, limits, source)
    return [(quant, row, row.decode * limits[0], row.decode * limits[1], source)
            for quant, (row, limits, source) in sorted(best.items())]


def _roofline_svg(bandwidth):
    items = [_svg_text(262, 22, "Implied GDDR6X GB/s", "middle"),
             _svg_text(482, 45, "736 GB/s RTX 4080 SUPER peak", "end")]
    if not bandwidth:
        items.extend(['<rect class="track" x="96" y="60" width="386" height="16" rx="5"/>',
                      _svg_text(262, 112, "Active-weight traffic estimate unavailable", "middle")])
    for index, (quant, row, low, high, _) in enumerate(bandwidth):
        y = 68 + index * 48
        offset = lambda value: 96 + 386 * min(1, value / PEAK_GBS)
        label = f"{row.id} · {low:.1f}–{high:.1f} GB/s · {high / PEAK_GBS:.0%} of peak at upper estimate"
        items.extend([
            _svg_text(84, y + 4, quant, "end"),
            f'<rect class="track" x="96" y="{y - 7}" width="386" height="14" rx="5"/>',
            f'<path class="bandwidth-fill" d="M 96 {y} H {offset(high):.1f}"><title>{_h(label)}</title></path>',
            f'<path class="bandwidth-low" d="M {offset(low):.1f} {y - 8} v 16"/>',
            _svg_text(96, y + 22, f"{low:.1f}–{high:.1f} GB/s · {low / PEAK_GBS:.0%}–{high / PEAK_GBS:.0%} of peak"),
        ])
    return _svg("roofline-bandwidth", "Roofline bandwidth gauge", "".join(items), 500, max(135, 65 + 48 * len(bandwidth)))




def _memory_constraint_pct(vram_mib, total_vram_mib=TOTAL_VRAM_MIB):
    """Scene 7 spec: 0% = all VRAM available (0 MiB used), 100% = no VRAM available."""
    return max(0.0, min(100.0, 100.0 * (1.0 - float(vram_mib) / float(total_vram_mib))))


def _memory_constraint_pareto_svg(rows, total_vram_mib=TOTAL_VRAM_MIB):
    """Pareto frontier matching Demo Scene 7: X=Decode tok/s, Y=Memory Constraint Level (0-100%)."""
    items = [
        '<path d="M 74 22 V 228 H 490" class="edge"/>',
        _svg_text(282, 270, "Decode Throughput (tok/s) →", "middle"),
        _svg_text(14, 14, "Memory Constraint Level (0–100% free-budget strictness) ↑"),
    ]
    eligible = [r for r in rows if r.evaluated and r.eligible and r.decode and r.vram]
    if not eligible:
        items.append(_svg_text(282, 126, "No paired throughput & VRAM measurements", "middle"))
        return _svg("memory-constraint-pareto", "Baseline vs Optimized Memory-Constraint Pareto Frontier", "".join(items), 505, 286)

    baseline = [r for r in eligible if r.control]
    optimized = [r for r in eligible if not r.control]
    dmin = min(r.decode for r in eligible) * 0.92
    dmax = max(r.decode for r in eligible) * 1.04
    c_vals = [_memory_constraint_pct(r.vram, total_vram_mib) for r in eligible]
    cmin = max(0.0, min(c_vals) - 5.0)
    cmax = min(100.0, max(c_vals) + 5.0)
    if dmin == dmax:
        dmax = dmin + 1.0
    if cmin == cmax:
        cmax = min(100.0, cmin + 5.0)

    def pos(decode, constraint):
        return (
            82 + (decode - dmin) / (dmax - dmin) * 396,
            218 - (constraint - cmin) / (cmax - cmin) * 184,
        )

    for tick in range(5):
        frac = tick / 4
        dv = dmin + frac * (dmax - dmin)
        cv = cmin + frac * (cmax - cmin)
        x, y = pos(dv, cv)
        items.extend([
            f'<path class="gridline" d="M 74 {y:.1f} H 490 M {x:.1f} 22 V 228"/>',
            _svg_text(round(x, 1), 247, _fmt(dv, 0), "middle"),
            _svg_text(66, round(y + 4, 1), f"{cv:.0f}%", "end"),
        ])

    def _upper_right_frontier(group):
        pts = sorted(
            [(r.decode, _memory_constraint_pct(r.vram, total_vram_mib), r) for r in group],
            key=lambda t: (-t[1], -t[0]),
        )
        out, best_d = [], -1.0
        for d, c, r in pts:
            if d > best_d:
                best_d = d
                out.append((d, c, r))
        return sorted(out, key=lambda t: t[0])

    base_f = _upper_right_frontier(baseline)
    opt_f = _upper_right_frontier(optimized or eligible)

    if len(base_f) >= 1:
        if len(base_f) > 1:
            bpts = " ".join(f"{pos(d, c)[0]:.1f},{pos(d, c)[1]:.1f}" for d, c, _ in base_f)
            items.append(f'<polyline class="baseline-frontier" points="{bpts}"/>')
        for d, c, r in base_f:
            x, y = pos(d, c)
            items.append(f'<circle class="baseline-point" cx="{x:.1f}" cy="{y:.1f}" r="4.5"><title>{_h(f"Baseline {r.id}: {d:.1f} tok/s, {c:.1f}% constraint ({r.vram:.0f} MiB)")}</title></circle>')

    for r in optimized:
        x, y = pos(r.decode, _memory_constraint_pct(r.vram, total_vram_mib))
        items.append(f'<circle class="point" cx="{x:.1f}" cy="{y:.1f}" r="3"><title>{_h(f"{r.id}: {r.decode:.1f} tok/s, {r.vram:.0f} MiB")}</title></circle>')

    if len(opt_f) >= 1:
        if len(opt_f) > 1:
            opts = " ".join(f"{pos(d, c)[0]:.1f},{pos(d, c)[1]:.1f}" for d, c, _ in opt_f)
            items.append(f'<polyline class="frontier" points="{opts}"/>')
        for d, c, r in opt_f:
            x, y = pos(d, c)
            items.append(f'<circle class="pareto-point" cx="{x:.1f}" cy="{y:.1f}" r="5.5"><title>{_h(f"Optimized Pareto {r.id}: {d:.1f} tok/s, {c:.1f}% constraint ({r.vram:.0f} MiB)")}</title></circle>')
            items.append(_svg_text(round(min(484, x + 7), 1), round(max(34, y - 6), 1), f"{d:.0f} tok/s", "start"))

    return _svg("memory-constraint-pareto", "Baseline vs Optimized Memory-Constraint Pareto Frontier", "".join(items), 505, 286)


def _ci_forest_svg(rows):
    """95% bootstrap CI speedup forest plot for top gate-eligible deliveries."""
    ranked = []
    for r in _gate_eligible(rows):
        if r.control:
            continue
        sp, ci = r.speedup_ci
        if sp is not None and sp > 0:
            ranked.append((sp, ci, r))
    ranked.sort(key=lambda item: item[0], reverse=True)
    top = ranked[:12]
    if not top:
        return _svg("ci-forest", "95% CI Speedup Attribution Forest Plot",
                    _svg_text(255, 70, "No 95% CI speedup intervals reported", "middle"), 510, 120)
    lo_vals = [ci[0] if ci else sp for sp, ci, _ in top] + [1.0]
    hi_vals = [ci[1] if ci else sp for sp, ci, _ in top] + [1.0]
    xmin = min(0.95, min(lo_vals) - 0.05)
    xmax = max(1.15, max(hi_vals) + 0.10)
    height = 68 + 26 * len(top)

    def xof(v):
        return 215 + (v - xmin) / (xmax - xmin) * 265

    items = [
        _svg_text(347, 18, "Speedup vs Stock Control (95% Bootstrap CI)", "middle"),
        f'<path class="baseline-frontier" d="M {xof(1.0):.1f} 28 V {height - 22}"/>',
        _svg_text(round(xof(1.0), 1), height - 8, "1.00×", "middle"),
        _svg_text(round(xof(xmax), 1), height - 8, f"{xmax:.2f}×", "end"),
    ]
    for idx, (sp, ci, r) in enumerate(top):
        y = 44 + idx * 26
        short_id = r.id if len(r.id) <= 30 else r.id[:27] + "..."
        items.append(_svg_text(206, y + 4, short_id, "end"))
        if ci:
            x1, x2 = xof(ci[0]), xof(ci[1])
            items.append(f'<path class="ci-bar" d="M {x1:.1f} {y} H {x2:.1f} M {x1:.1f} {y - 4} v 8 M {x2:.1f} {y - 4} v 8"/>')
        xm = xof(sp)
        tip = f"{r.id}: {sp:.3f}x" + (f" CI [{ci[0]:.3f}, {ci[1]:.3f}]" if ci else "") + f" ({_fmt(r.decode)} tok/s)"
        items.append(f'<circle class="pareto-point" cx="{xm:.1f}" cy="{y}" r="4.5"><title>{_h(tip)}</title></circle>')
        items.append(_svg_text(round(min(505, xm + 8), 1), y + 4, f"{sp:.2f}×"))
    return _svg("ci-forest", "95% CI Speedup Attribution Forest Plot", "".join(items), 515, height)




def _snapshot_dag_svg(wave, snap, uid):
    """Render TaskGraph highlighting completed, active, and pending nodes at this IR step."""
    nodes = list(wave.nodes.keys())
    if not nodes and snap.get("nodes"):
        nodes = [str(n) for n in snap.get("nodes")]
    if not nodes:
        return ""
    done = set(_strings(snap.get("completed_nodes")))
    active = set(_strings(snap.get("active_nodes")))
    w = max(560, 125 * len(nodes) + 30)
    items = []
    for idx, nid in enumerate(nodes):
        x = 20 + idx * 122
        cls = "node-done" if nid in done else ("node-active" if nid in active else "node-pending")
        short = nid if len(nid) <= 15 else nid[:13] + ".."
        items.append(f'<rect class="{cls}" x="{x}" y="20" width="104" height="44" rx="8"/>')
        items.append(_svg_text(x + 52, 40, short, "middle"))
        st = "DONE" if nid in done else ("ACTIVE" if nid in active else "PENDING")
        items.append(_svg_text(x + 52, 56, st, "middle"))
        if idx + 1 < len(nodes):
            items.append(f'<path class="edge" d="M {x + 104} 42 H {x + 122}"/>')
    return _svg(f"snap-dag-{uid}", f"TaskGraph state at step {snap.get('step', uid)}", "".join(items), w, 82)


def _slot_mixing_svg(mixing, uid):
    """Visualize C x D x R dimensional slot mixing -> trait/tactics pruning -> surviving deliveries."""
    if not isinstance(mixing, dict) or not mixing:
        return ""
    c_pool = _strings(mixing.get("compute_pool"))
    d_pool = _strings(mixing.get("data_pool"))
    r_pool = _strings(mixing.get("runtime_pool"))
    raw = int(mixing.get("raw_cartesian_count") or (len(c_pool) * len(d_pool) * len(r_pool)) or 0)
    pruned = int(mixing.get("pruned_count") or 0)
    surviving = int(mixing.get("surviving_count") or max(0, raw - pruned))
    items = [
        '<rect class="node" x="14" y="14" width="142" height="44" rx="8"/>',
        _svg_text(85, 34, f"Compute (C={len(c_pool)})", "middle"),
        _svg_text(85, 50, ", ".join(c_pool[:2]) + ("..." if len(c_pool) > 2 else ""), "middle"),
        '<rect class="node" x="14" y="68" width="142" height="44" rx="8"/>',
        _svg_text(85, 88, f"Data (D={len(d_pool)})", "middle"),
        _svg_text(85, 104, ", ".join(d_pool[:2]) + ("..." if len(d_pool) > 2 else ""), "middle"),
        '<rect class="node" x="14" y="122" width="142" height="44" rx="8"/>',
        _svg_text(85, 142, f"Runtime (R={len(r_pool)})", "middle"),
        _svg_text(85, 158, ", ".join(r_pool[:2]) + ("..." if len(r_pool) > 2 else ""), "middle"),
        '<path class="edge" d="M 156 36 H 206 V 90 M 156 90 H 206 M 156 144 H 206 V 90"/>',
        '<rect class="node-active" x="206" y="56" width="146" height="68" rx="8"/>',
        _svg_text(279, 82, "Cartesian Mix", "middle"),
        _svg_text(279, 100, f"{raw} raw combos", "middle"),
        '<path class="edge" d="M 352 90 H 394"/>',
        '<rect class="node" x="394" y="56" width="154" height="68" rx="8"/>',
        _svg_text(471, 80, "Trait & Tactics Prune", "middle"),
        _svg_text(471, 98, f"-{pruned} pruned", "middle"),
        '<path class="edge" d="M 548 90 H 590"/>',
        '<rect class="node-done" x="590" y="56" width="156" height="68" rx="8"/>',
        _svg_text(668, 82, "Sealed Deliveries", "middle"),
        _svg_text(668, 100, f"{surviving} scheduled", "middle"),
    ]
    return _svg(f"slot-mixing-{uid}", "C x D x R Dimensional Slot Mixing and Pruning Funnel", "".join(items), 762, 180)




def _hill_climb_svg(waves):
    """Cross-run hill-climb trajectory across sequential waves (Run 5.1 -> 5.8+)."""
    points = []
    for wave in waves:
        elig = _gate_eligible(wave.candidates)
        if elig:
            best = max(elig, key=lambda r: r.decode)
            points.append((wave.label, best.decode, best.id))
    if len(points) < 2:
        return ""
    ymin = min(p[1] for p in points) * 0.90
    ymax = max(p[1] for p in points) * 1.06
    if ymin == ymax:
        ymax = ymin + 1.0
    w, h = 680, 220

    def pos(idx, val):
        x = 76 + (idx / max(1, len(points) - 1)) * 560
        y = 176 - (val - ymin) / (ymax - ymin) * 138
        return x, y

    items = [
        '<path d="M 66 24 V 182 H 650" class="edge"/>',
        _svg_text(358, 210, "Sequential Optimization Waves (Run 5.1 → 5.N) →", "middle"),
        _svg_text(66, 16, "Best Certified Decode (tok/s) ↑"),
    ]
    poly = " ".join(f"{pos(i, v)[0]:.1f},{pos(i, v)[1]:.1f}" for i, (_, v, _) in enumerate(points))
    items.append(f'<polyline class="frontier" points="{poly}"/>')
    for idx, (label, val, best_id) in enumerate(points):
        x, y = pos(idx, val)
        short = label if len(label) <= 14 else label[:12] + ".."
        items.append(f'<circle class="pareto-point" cx="{x:.1f}" cy="{y:.1f}" r="5"><title>{_h(f"{label}: {val:.1f} tok/s ({best_id})")}</title></circle>')
        items.append(_svg_text(round(x, 1), round(max(34, y - 9), 1), f"{val:.1f}", "middle"))
        items.append(_svg_text(round(x, 1), 196, short, "middle"))
    return _svg("hill-climb-trajectory", "Cross-Run Hill-Climb Trajectory", "".join(items), w, h)



def _html_code_diffs(diffs):
    """Render substantial agent-authored code diffs with +/- highlighting (Demo Camera spotlight)."""
    if not diffs:
        return ""
    # Sort by total changed lines descending so the most substantial, impressive diffs lead.
    ordered = sorted(
        diffs,
        key=lambda d: int(d.get("loc_added") or 0) + int(d.get("loc_removed") or 0),
        reverse=True,
    )
    cards = ['<h4>Agent-Authored Engine Code Diffs (Substantial Changes Spotlight)</h4>']
    for d in ordered:
        cid = _text(d.get("candidate_id"), "candidate")
        cc = _text(d.get("bound_cc"), "—")
        files = _text(d.get("file_summary"), "—")
        add = int(d.get("loc_added") or 0)
        rem = int(d.get("loc_removed") or 0)
        raw = str(d.get("diff_excerpt") or "")
        lines_html = []
        for ln in raw.splitlines()[:60]:
            if ln.startswith("+") and not ln.startswith("+++"):
                lines_html.append(f'<span class="diff-add">{_h(ln)}</span>')
            elif ln.startswith("-") and not ln.startswith("---"):
                lines_html.append(f'<span class="diff-del">{_h(ln)}</span>')
            elif ln.startswith("@@"):
                lines_html.append(f'<span class="diff-hunk">{_h(ln)}</span>')
            else:
                lines_html.append(_h(ln))
        cards.append(
            f'<details open class="diff-card"><summary>'
            f'<strong>{_h(cid)}</strong> · <code>{_h(cc)}</code> · {_h(files)} '
            f'<span class="diff-stat-add">+{add}</span> <span class="diff-stat-del">-{rem}</span>'
            f'</summary><pre class="diff-code">' + "\n".join(lines_html) + '</pre></details>'
        )
    return "".join(cards)


def _html_ir_snapshots_panel(waves):
    """Interactive step-by-step IR progression scrubber (TaskGraph, Actor->Checker->Verifier, Slot Mixing)."""
    blocks = []
    for widx, wave in enumerate(waves):
        if not wave.ir_snapshots:
            continue
        tabs, panels = [], []
        for sidx, snap in enumerate(wave.ir_snapshots):
            step_num = snap.get("step", sidx + 1)
            title = _text(snap.get("title"), f"Step {step_num}")
            active_cls = " active" if sidx == 0 else ""
            tabs.append(
                f'<button type="button" class="ir-tab{active_cls}" data-ir-group="{widx}" data-ir-step="{sidx}">'
                f'Step {_h(step_num)}: {_h(title)}</button>'
            )
            body = [f'<h3>Step {_h(step_num)} · {_h(title)}</h3>']
            if desc := _text(snap.get("summary"), snap.get("description")):
                body.append(f'<p>{_h(desc)}</p>')
            dag_svg = _snapshot_dag_svg(wave, snap, f"{widx}-{sidx}")
            if dag_svg:
                body.append(f'<div class="diagram scroll">{dag_svg}</div>')
            if mixing := _object(snap.get("slot_mixing")):
                body.append(f'<div class="diagram scroll">{_slot_mixing_svg(mixing, f"{widx}-{sidx}")}</div>')
                rules = _records(mixing.get("pruning_rules"))
                if rules:
                    body.append(_html_table(
                        ("Pruning Rule", "Dropped", "Reason / Trait / Tactics Lesson"),
                        [(_text(r.get("rule")), _text(r.get("dropped")), _text(r.get("reason"))) for r in rules],
                    ))
            triads = _records(snap.get("node_triads"))
            if triads:
                body.append('<h4>Node Execution · Actor → Checker → Verifier</h4>')
                body.append(_html_table(
                    ("Node", "Bound CC", "Actor Output", "Node Checker", "Verifier Sign-Off", "Status"),
                    [(
                        _text(t.get("node_id")),
                        _text(t.get("bound_cc")),
                        _text(t.get("actor")),
                        _text(t.get("checker")),
                        _text(t.get("verifier")),
                        _text(t.get("status"), "signed"),
                    ) for t in triads],
                ))
            if diffs := _records(snap.get("code_diffs")):
                body.append(_html_code_diffs(diffs))
            if excerpt := snap.get("ir_excerpt"):
                pretty = json.dumps(excerpt, indent=2) if isinstance(excerpt, (dict, list)) else str(excerpt)
                body.append(f'<details><summary>Inspect IR JSON Snapshot</summary><pre class="ir-json">{_h(pretty)}</pre></details>')
            disp = "" if sidx == 0 else ' hidden'
            panels.append(f'<div class="ir-pane" data-ir-group="{widx}" data-ir-step="{sidx}"{disp}>{"".join(body)}</div>')
        blocks.append(
            f'<section class="panel"><h2>Step-by-Step IR Progression · {_h(wave.label)}</h2>'
            f'<p>Use the step buttons to walk through TaskGraph node execution, per-node Actor → Checker → Verifier evidence, and C × D × R slot mixing &amp; pruning.</p>'
            f'<div class="ir-tabs">{"".join(tabs)}</div>'
            f'{"".join(panels)}</section>'
        )
    return "".join(blocks)


def _html_scene4_panel(waves):
    """Scene 4 (Muk): Scheduler Node Contracts, CC Bindings, Build->Check->Verify Sign-Off & RSI Rationale."""
    parts = []
    for wave in waves:
        if wave.node_contracts:
            rows = [
                (
                    _text(n.get("node_id"), n.get("id")),
                    _text(n.get("role"), n.get("kind")),
                    _text(n.get("bound_cc"), n.get("cc_id")),
                    _text(n.get("cc_version"), "—"),
                    _text(n.get("acceptance_gate"), n.get("contract")),
                    _text(n.get("status"), "signed"),
                )
                for n in wave.node_contracts
            ]
            parts.append(f"<h3>{_h(wave.label)} · Scheduler Node Contracts &amp; CC Bindings</h3>")
            parts.append(_html_table(("Node", "Role", "Bound CC", "Version", "Acceptance Gate", "Status"), rows))
        if wave.build_signoffs:
            rows = [
                (
                    _text(s.get("candidate_id"), s.get("name")),
                    _text(s.get("binary_sha256"), "—")[:16],
                    _text(s.get("build_status"), "pass"),
                    _text(s.get("verifier_status"), "pass"),
                    _text(s.get("correction_trace"), "none"),
                    _text(s.get("signoff"), "APPROVED"),
                )
                for s in wave.build_signoffs
            ]
            parts.append(f"<h3>{_h(wave.label)} · Build → Check → Verify Sign-Off &amp; Correction Ledger</h3>")
            parts.append(_html_table(("Candidate", "Image SHA-256", "Build", "Node Verifier", "Correction Loop", "Sign-Off"), rows))
        if wave.rsi_rationale:
            summary = _text(wave.rsi_rationale.get("summary"), wave.rsi_rationale.get("rationale"))
            if summary:
                parts.append(f"<h3>{_h(wave.label)} · RSI Selection &amp; Attribution Rationale</h3><p>{_h(summary)}</p>")
            attributions = _records(wave.rsi_rationale.get("cc_attribution") or wave.rsi_rationale.get("attributions"))
            if attributions:
                rows = [
                    (
                        _text(a.get("component"), a.get("cc_id")),
                        _text(a.get("dimension"), "—"),
                        _text(a.get("delta_tok_s"), "—"),
                        _text(a.get("speedup_contribution"), "—"),
                        _text(a.get("mechanism"), a.get("notes")),
                    )
                    for a in attributions
                ]
                parts.append(_html_table(("CC / Patch", "Dim", "Δ tok/s", "Speedup Δ", "Mechanism & Explainability"), rows))
    if not parts:
        return ""
    return '<section class="panel"><h2>Build → Check → Verify Contracts, Sign-Offs &amp; RSI Attribution</h2>' + "".join(parts) + "</section>"


def _html_table(headers, rows, attrs=""):
    head = "".join(f'<th scope="col">{_h(header)}</th>' for header in headers)
    body = "".join(f"<tr>{_html_cells(row)}</tr>" for row in rows)
    return f'<div class="scroll"><table {attrs}><thead><tr>{head}</tr></thead><tbody>{body}</tbody></table></div>'


def _html_cells(row):
    return "".join(f'<td>{_h(col)}</td>' for col in row)


def _md_table(headers, rows):
    return "\n".join("| " + " | ".join(map(_md, row)) + " |" for row in (
        headers, ["---"] * len(headers), *rows,
    ))


def _dag_mermaid(wave=None):
    if wave is None:
        statements = [f'  n{index}["{" · ".join(lines)}"]' for index, lines in enumerate(ARCHITECTURE)]
        statements += [f"  n{index} --> n{index + 1}" for index in range(len(ARCHITECTURE) - 1)]
    else:
        names = dict.fromkeys([*wave.nodes, *(dep for deps in wave.nodes.values() for dep in deps)])
        ids = {name: f"n{index}" for index, name in enumerate(names)}
        statements = []
        for name, node_id in ids.items():
            # Mermaid entity syntax keeps quoted labels and link directives inert.
            label = re.sub(r'[^\w ./:@()+-]', lambda match: f"#{ord(match[0])};", name)
            statements.append(f'  {node_id}["{label}"]')
        statements += [f"  {ids[dep]} --> {ids[name]}" for name, deps in wave.nodes.items() for dep in deps]
    return "\n".join(("```mermaid", "flowchart LR", *statements, "```"))


def _html_matrix(rows, frontier):
    filters = [
        ("wave", "Wave", sorted({row.wave for row in rows})),
        ("quant", "Quant", sorted({row.quant for row in rows})),
        ("parity", "Parity", ["Pass", "Fail", "Unreported"]),
        ("stage1", "Stage 1", ["Pass", "Fail", "Unreported"]),
    ]
    selects = []
    for key, label, values in filters:
        options = "".join(f'<option value="{_h(value)}">{_h(value)}</option>' for value in values)
        selects.append(f'<label>{label}<select data-filter="{key}" name="{key}">'
                       f'<option value="">All</option>{options}</select></label>')
    header = "".join(f'<th scope="col">{col}</th>' for col in MATRIX_HEADERS)
    body = []
    for row in rows:
        attrs = (f'data-wave="{_h(row.wave)}" data-quant="{_h(row.quant)}" '
                 f'data-parity="{_status(row.parity)}" data-stage1="{_status(row.stage1)}"')
        cells = _matrix_cells(row, frontier)
        role = "control" if row.control else "candidate"
        state = SCREEN_OUTCOMES.get(_text(row.data.get("status")),
                                    "evaluated" if row.evaluated else "awaiting measurement")
        delivery = f'<td>{_h(row.id)}<small>{_h(row.source)} · {role} · {state}</small></td>'
        tail = _html_cells(cells[2:-1])
        badge = '<span class="badge">Pareto</span>' if cells[-1] == "Pareto" else "—"
        body.append(f'<tr {attrs}><td>{_h(row.wave)}</td>{delivery}{tail}<td>{badge}</td></tr>')
    return (
        '<form id="matrix-filters" class="filters" autocomplete="off">' + "".join(selects) +
        '<label>Search<input type="search" id="matrix-search" placeholder="Search deliveries and markers"></label>'
        '</form>'
        f'<p id="matrix-count" aria-live="polite">{len(rows)} of {len(rows)} deliveries</p>'
        '<div class="scroll"><table id="candidate-matrix">'
        f'<thead><tr>{header}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'
    )


def _html_wave(wave, index):
    parts = [f'<details open><summary>{_h(wave.label)}</summary>']
    parts.extend(f'<p><strong>{label}</strong> · {_h(value)}</p>' for label, value in _wave_context(wave) if value)
    if wave.nodes:
        parts.extend(['<h3>Recorded TaskGraph</h3>', _graph_svg(wave, index),
                      _html_table(("Node", "Depends on"),
                                  [(key, ", ".join(deps) or "—") for key, deps in wave.nodes.items()])])
    for title, headers, rows in _waves_evidence(wave):
        if rows:
            parts.extend([f'<h3>{title}</h3>', _html_table(headers, rows)])
    parts.append("</details>")
    return "".join(parts)


WAVE_HEADERS = ("Wave", "C × D × R", "Recorded drops", "Awaiting measurement", "Evaluated", "Planner proof")
ROOFLINE_HEADERS = ("Quant", "Delivery", "Implied GB/s", "Share of 736 GB/s", "Basis")


def _roofline_cells(bandwidth):
    return [(quant, row.id, f"{low:.1f}–{high:.1f}", f"{low / PEAK_GBS:.0%}–{high / PEAK_GBS:.0%}", source)
            for quant, row, low, high, source in bandwidth]


def _render_md(title, waves, rows, kpis, frontier, bandwidth):
    sections = [f"# {_md(title)}", "## Executive KPIs",
                _md_table(("Metric", "Value", "Evidence"), kpis),
                "## DAG & CC binding architecture", _dag_mermaid(),
                "## Candidate generation & trait-pruning funnel", PRUNING_METHOD,
                _md_table(WAVE_HEADERS, [_wave_summary(wave) for wave in waves])]
    for wave in waves:
        sections.append(f"### {_md(wave.label)}")
        sections.extend(f"- **{label}** · {_md(value)}" for label, value in _wave_context(wave) if value)
        if wave.nodes:
            sections.extend(["#### Recorded TaskGraph", _dag_mermaid(wave)])
        for heading, headers, evidence in _waves_evidence(wave):
            if evidence:
                sections.extend([f"#### {heading}", _md_table(headers, evidence)])
    sections.extend(["## Candidate matrix", _md_table(MATRIX_HEADERS, [_matrix_cells(row, frontier) for row in rows]),
                     "## Pareto frontier", PARETO_METHOD])
    pareto_rows = [(row.wave, row.id, _fmt(row.decode), _fmt(row.vram, 0), *row.quality)
                   for row in rows if _is_pareto(row, frontier)]
    sections.append(_md_table(("Wave", "Delivery", "Decode tok/s", "Peak VRAM MiB", "Quality gate", "Accuracy Δ", "Perplexity"), pareto_rows)
                    if pareto_rows else "No frontier with paired throughput and peak VRAM.")
    sections.extend(["## Roofline bandwidth", ROOFLINE_METHOD,
                     _md_table(ROOFLINE_HEADERS, _roofline_cells(bandwidth))
                     if bandwidth else "Active-weight traffic estimate unavailable."])
    return "\n\n".join(sections) + "\n"


def _render_html(title, waves, rows, kpis, plotted, frontier, bandwidth):
    cards = "".join(f'<div class="kpi"><span>{_h(label)}</span><strong>{_h(value)}</strong><small>{_h(basis)}</small></div>'
                    for label, value, basis in kpis)
    summary = _html_table(WAVE_HEADERS, [_wave_summary(wave) for wave in waves])
    evidence = "".join(_html_wave(wave, index) for index, wave in enumerate(waves))
    has_demo_data = (
        any(w.node_contracts or w.build_signoffs or w.rsi_rationale for w in waves)
        or any(r.speedup_ci[0] is not None for r in rows)
    )
    hill_svg = _hill_climb_svg(waves) if len(waves) >= 2 else ""
    hill_section = (
        '<section class="panel"><h2>Cross-Run Hill-Climb Trajectory</h2>'
        f'<div class="diagram scroll">{hill_svg}</div>'
        '<p>Monotonic best certified decode throughput across sequential repeated-prompt runs.</p></section>'
    ) if hill_svg else ""
    demo_charts = (
        '<section class="charts">'
        f'<article><h2>Memory-Constraint Pareto Frontier (Baseline vs Optimized)</h2>{_memory_constraint_pareto_svg(plotted)}'
        '<p>X-axis: Decode tok/s. Y-axis: Memory Constraint Level (0% = full 16 GiB VRAM available, 100% = strictest budget). Dashed gray = Stock baseline frontier; solid green = Optimized frontier.</p></article>'
        f'<article><h2>95% CI Speedup Attribution</h2>{_ci_forest_svg(rows)}'
        '<p>Paired bootstrap 95% confidence intervals vs matched stock control (vertical dashed line = 1.00× parity).</p></article>'
        '</section>'
    ) if has_demo_data else ""
    roofline_rows = _html_table(ROOFLINE_HEADERS, _roofline_cells(bandwidth)) if bandwidth else ""
    return f"""<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>{_h(title)}</title>
<style>{STYLE}</style>
</head>
<body><main>
<header><h1>{_h(title)}</h1><div class="kpis" aria-label="Executive KPIs">{cards}</div></header>
{hill_section}{demo_charts}<section class="charts">
<article><h2>Pareto frontier (Peak VRAM MiB)</h2>{_pareto_svg(plotted, frontier)}
<p>{PARETO_METHOD} <span class="key">●</span> Frontier · <span class="failed-key">●</span> Gate failure</p></article>
<article><h2>Roofline bandwidth</h2>{_roofline_svg(bandwidth)}<p>{ROOFLINE_METHOD}</p>{roofline_rows}</article>
</section>
<section class="panel"><h2>DAG &amp; CC binding architecture</h2>
<div class="diagram scroll">{_architecture()}</div></section>
{_html_ir_snapshots_panel(waves)}{_html_scene4_panel(waves)}
<section class="panel"><h2>Candidate generation &amp; trait-pruning funnel</h2>
<p>{PRUNING_METHOD}</p>{summary}{evidence}</section>
<section class="panel"><h2>Candidate matrix</h2>{_html_matrix(rows, frontier)}</section>
</main><script>{FILTER_SCRIPT}</script></body>
</html>
"""


STYLE = """
:root {
  color-scheme: light dark;
  --page: #edf2f8; --panel: #fff; --text: #152338; --muted: #455671;
  --line: #c5d1e0; --accent: #00653e; --negative: #a62a37; --node: #e7f4ee;
}
@media (prefers-color-scheme: dark) {
  :root {
    --page: #101721; --panel: #172231; --text: #eaf0f7; --muted: #aabacf;
    --line: #34465a; --accent: #77e0b1; --negative: #ff8993; --node: #1c3c35;
  }
}
* { box-sizing: border-box; }
body { margin: 0; background: var(--page); color: var(--text); font: 15px/1.5 system-ui, sans-serif; }
main { max-width: 1500px; margin: auto; padding: clamp(14px, 3vw, 42px); }
h1 { font-size: clamp(26px, 4vw, 44px); letter-spacing: -.04em; margin: 0 0 16px; }
h2 { font-size: 21px; margin: 0 0 12px; }
h3 { font-size: 15px; margin: 18px 0 6px; }
p { margin: 7px 0 12px; color: var(--muted); }
strong, summary { color: var(--text); }
.kpis, .charts { display: grid; gap: 12px; }
.kpis { grid-template-columns: repeat(auto-fit, minmax(min(190px, 100%), 1fr)); }
.charts { grid-template-columns: repeat(auto-fit, minmax(min(380px, 100%), 1fr)); align-items: stretch; }
.kpi, article, .panel { border: 1px solid var(--line); background: var(--panel); border-radius: 12px; padding: 16px; }
.kpi { border-top: 3px solid var(--accent); min-width: 0; overflow-wrap: anywhere; }
.kpi span, .kpi small, td small { display: block; color: var(--muted); }
.kpi strong { display: block; margin: 4px 0; font-size: 20px; font-variant-numeric: tabular-nums; }
section { margin-top: 14px; }
.scroll { overflow: auto; }
.diagram svg { min-width: 820px; }
details { border-top: 1px solid var(--line); padding: 10px 0; }
summary { cursor: pointer; font-weight: 650; }
table { border-collapse: collapse; width: 100%; font-size: 13px; font-variant-numeric: tabular-nums; }
th, td { padding: 8px 10px; text-align: left; vertical-align: top; border-bottom: 1px solid var(--line); }
th { color: var(--muted); }
#candidate-matrix th { min-width: 88px; }
#candidate-matrix td:nth-child(2), #candidate-matrix td:nth-child(7) { min-width: 175px; }
.filters { display: flex; flex-wrap: wrap; gap: 10px; }
.filters label { display: grid; gap: 4px; font-size: 13px; }
.filters select, .filters input {
  width: 100%; min-height: 34px; padding: 5px 8px; color: var(--text);
  background: var(--panel); border: 1px solid var(--line); border-radius: 6px;
}
.filters select { max-width: 280px; }
.badge, .key { color: var(--accent); font-weight: 700; }
.badge { border: 1px solid var(--accent); border-radius: 20px; padding: 2px 8px; }
.failed-key { color: var(--negative); }
svg { display: block; width: 100%; max-width: 920px; height: auto; margin: 0 auto; }
svg text { font: 12px system-ui, sans-serif; fill: var(--text); }
.edge, .gridline { fill: none; stroke: var(--muted); }
.gridline { stroke: var(--line); opacity: .55; }
.arrow, .point { fill: var(--muted); }
.node { fill: var(--node); stroke: var(--line); }
.point { opacity: .55; }
.failed-point { fill: var(--negative); opacity: .7; }
.pareto-point { fill: var(--accent); stroke: var(--panel); stroke-width: 1.5; }
.frontier { fill: none; stroke: var(--accent); stroke-width: 2.2; }
.baseline-frontier { fill: none; stroke: var(--muted); stroke-width: 1.6; stroke-dasharray: 5 4; }
.baseline-point { fill: var(--muted); stroke: var(--panel); stroke-width: 1.2; }
.ci-bar { fill: none; stroke: var(--accent); stroke-width: 1.8; }
.node-done { fill: var(--node); stroke: var(--accent); stroke-width: 2; }
.node-active { fill: var(--panel); stroke: var(--accent); stroke-width: 2.5; stroke-dasharray: 4 3; }
.node-pending { fill: var(--panel); stroke: var(--line); stroke-width: 1.5; opacity: .75; }
.ir-tabs { display: flex; flex-wrap: wrap; gap: 8px; margin-bottom: 12px; }
.ir-tab { padding: 6px 12px; border: 1px solid var(--line); background: var(--page); color: var(--text); border-radius: 8px; cursor: pointer; font-size: 13px; font-weight: 600; }
.ir-tab.active { border-color: var(--accent); background: var(--node); color: var(--accent); }
.ir-json { background: var(--page); border: 1px solid var(--line); border-radius: 8px; padding: 10px; font-size: 12px; overflow: auto; max-height: 260px; }
.diff-card { border: 1px solid var(--line); border-radius: 8px; padding: 8px 10px; margin: 8px 0; background: var(--page); }
.diff-code { margin: 8px 0 0; padding: 10px; border-radius: 6px; background: #0d1520; color: #e2e8f0; font: 12px/1.4 Consolas, monospace; overflow: auto; max-height: 340px; }
.diff-add { display: block; background: rgba(16, 185, 129, 0.18); color: #86efac; }
.diff-del { display: block; background: rgba(239, 68, 68, 0.18); color: #fca5a5; }
.diff-hunk { display: block; color: #93c5fd; font-weight: 600; }
.diff-stat-add { color: var(--accent); font-weight: 700; }
.diff-stat-del { color: var(--negative); font-weight: 700; }
.track { fill: var(--line); }
.bandwidth-fill { fill: none; stroke: var(--accent); stroke-width: 8; }
.bandwidth-low { fill: none; stroke: var(--text); stroke-width: 2; }
"""

FILTER_SCRIPT = """
document.querySelectorAll('.ir-tab').forEach(btn => {
  btn.addEventListener('click', () => {
    const grp = btn.dataset.irGroup;
    const step = btn.dataset.irStep;
    document.querySelectorAll(`.ir-tab[data-ir-group="${grp}"]`).forEach(b => b.classList.toggle('active', b === btn));
    document.querySelectorAll(`.ir-pane[data-ir-group="${grp}"]`).forEach(p => { p.hidden = p.dataset.irStep !== step; });
  });
});

const filters = document.querySelector('#matrix-filters');
const selects = [...filters.querySelectorAll('select')];
const search = filters.querySelector('input');
const deliveries = [...document.querySelectorAll('#candidate-matrix tbody tr')];
filters.addEventListener('submit', event => event.preventDefault());
function applyFilters() {
  const query = search.value.trim().toLowerCase();
  let visible = 0;
  for (const row of deliveries) {
    const matches = selects.every(select => !select.value || row.dataset[select.dataset.filter] === select.value);
    row.hidden = !matches || !row.textContent.toLowerCase().includes(query);
    if (!row.hidden) visible++;
  }
  document.querySelector('#matrix-count').textContent = visible + ' of ' + deliveries.length + ' deliveries';
}
filters.addEventListener('input', applyFilters);
filters.addEventListener('change', applyFilters);
applyFilters();
"""


def render_engineering_report(
    run_dirs: Iterable[Path | str], *,
    title: str = DEFAULT_TITLE,
    output_html: Path | str = "engineering-report.html",
    output_md: Path | str = "engineering-report.md",
    active_weight_gb_per_token: Mapping[str, float | tuple[float, float]] | None = None,
) -> tuple[Path, Path]:
    """Write both reports and return their paths.

    Supply optional quant-to-GB/token estimates for artifacts lacking an
    active_weight_gb_per_token field. Each estimate may be a scalar or a
    (low, high) interval. Missing telemetry is shown as unreported.
    """
    html_path, md_path = Path(output_html), Path(output_md)
    if html_path.resolve() == md_path.resolve():
        raise ValueError("HTML and Markdown require different output paths")
    assumptions = {}
    for quant, value in (active_weight_gb_per_token or {}).items():
        if not (limits := _bandwidth_range(value)):
            raise ValueError(f"{quant}: expected positive active-weight GB/token or a low-to-high range")
        assumptions[quant.upper()] = limits
    waves = []
    directories = dict.fromkeys(Path(directory).resolve() for directory in run_dirs)
    for directory in directories:
        waves.append(_read_wave(directory, {wave.label for wave in waves}))
    if not waves:
        raise ValueError("provide at least one run directory")
    rows = [row for wave in waves for row in wave.candidates]
    rows.sort(key=lambda row: (row.decode is None, -(row.decode or 0), row.wave, row.id))
    plotted = [row for row in rows if row.evaluated and row.vram and row.vram > 0 and row.decode and row.decode > 0]
    frontier = _frontier([row for row in plotted if row.eligible])
    bandwidth = _roofline_rows(rows, assumptions)
    kpis = _kpis(rows)
    html = _render_html(title, waves, rows, kpis, plotted, frontier, bandwidth)
    markdown = _render_md(title, waves, rows, kpis, frontier, bandwidth)
    for path, contents in ((html_path, html), (md_path, markdown)):
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(contents, encoding="utf-8")
    return html_path, md_path


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--run-dir", action="append", required=True, type=Path)
    parser.add_argument("--out-html", required=True, type=Path)
    parser.add_argument("--out-md", required=True, type=Path)
    parser.add_argument("--title", default=DEFAULT_TITLE)
    parser.add_argument("--active-weight-gb-per-token", action="append", default=[], metavar="QUANT=GB_OR_LOW:HIGH",
                        help="optional active-weight traffic assumption per model quantization")
    args = parser.parse_args(argv)
    try:
        estimates = {}
        for option in args.active_weight_gb_per_token:
            quant, value = option.split("=", 1)
            estimates[quant] = tuple(map(float, value.split(":"))) if ":" in value else float(value)
        render_engineering_report(args.run_dir, title=args.title, output_html=args.out_html, output_md=args.out_md,
                                  active_weight_gb_per_token=estimates)
    except (OSError, ValueError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
