"""Typed boundary between the Factory Scheduler and statistical prediction CCs."""
from __future__ import annotations

import hashlib
import json
import multiprocessing
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from math import isfinite


class AdapterUnavailable(RuntimeError):
    """The pinned method could not return a usable choice."""


@dataclass(frozen=True)
class PolicyPin:
    method: str
    revision: str

    def __post_init__(self):
        if (not isinstance(self.method, str) or not re.fullmatch(r"[a-z][a-z0-9_-]*", self.method)
                or not _digest(self.revision)):
            raise ValueError("A prediction policy requires a lowercase method ID and SHA-256 revision")


@dataclass(frozen=True)
class Candidate:
    id: str
    features: tuple[float, ...]
    digest: str


@dataclass(frozen=True)
class Observation:
    candidate: Candidate
    status: str
    receipt_digest: str
    speed: float | None = None
    parity: bool | None = None


@dataclass(frozen=True)
class CampaignContext:
    case_id: str
    plan_digest: str
    feature_schema_digest: str
    objective: str = "maximize_parity_passing_decode_tok_s"


@dataclass(frozen=True)
class Snapshot:
    campaign_id: str
    budget: int
    policy: PolicyPin
    candidates: tuple[Candidate, ...]
    observations: tuple[Observation, ...]
    seed: int
    stock_order: tuple[str, ...]
    fallback: PolicyPin | None = None
    context: CampaignContext | None = None
    decision_id: str | None = None


@dataclass(frozen=True)
class ModelInput:
    x: tuple[tuple[float, ...], ...]
    y: tuple[float, ...]
    candidates: tuple[tuple[float, ...], ...]
    seed: int
    stock_ranks: tuple[int, ...] = ()


@dataclass(frozen=True)
class ModelChoice:
    index: int
    forecast: float | None = None
    score: float | None = None
    reason: str = ""


@dataclass(frozen=True)
class Decision:
    candidate: Candidate
    pin: PolicyPin
    snapshot_digest: str
    forecast: float | None = None
    score: float | None = None
    reason: str = ""
    fallback_reason: str | None = None


@dataclass(frozen=True)
class AdaptiveDecision(Decision):
    strategy: dict = field(kw_only=True)


@dataclass(frozen=True)
class _Registration:
    adapter: Callable[[ModelInput], ModelChoice]
    fit: str


def digest_of(value) -> str:
    body = json.dumps(value, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(body.encode("utf-8")).hexdigest()


def _digest(value):
    return isinstance(value, str) and re.fullmatch(r"[0-9a-f]{64}", value) is not None


def _number(value):
    return type(value) in (int, float) and abs(value) <= 1.7976931348623157e308 and isfinite(value)


def _id(value):
    return isinstance(value, str) and bool(value.strip())


def _validate_candidate(candidate):
    if (not isinstance(candidate, Candidate) or not _id(candidate.id) or not _digest(candidate.digest)
            or type(candidate.features) is not tuple or not candidate.features
            or not all(_number(feature) for feature in candidate.features)):
        raise ValueError("A candidate requires an ID, finite feature row and SHA-256 input digest")


def validate_observation(observation):
    if not isinstance(observation, Observation) or not _digest(observation.receipt_digest):
        raise ValueError("An observation requires a SHA-256 receipt digest")
    _validate_candidate(observation.candidate)
    if observation.status == "measured":
        if not _number(observation.speed) or observation.speed <= 0 or type(observation.parity) is not bool:
            raise ValueError("A measured observation requires positive speed and boolean parity")
    elif (observation.status not in ("invalid_build", "missing_measurement")
          or observation.speed is not None or observation.parity is not None):
        raise ValueError("An unavailable measurement requires a valid failure status with no speed or parity")


def validate_snapshot(snapshot):
    if (not isinstance(snapshot, Snapshot) or not _id(snapshot.campaign_id)
            or type(snapshot.budget) is not int or snapshot.budget < 1
            or type(snapshot.seed) is not int or not 0 <= snapshot.seed < 2**32
            or not isinstance(snapshot.policy, PolicyPin)
            or (snapshot.fallback is not None
                and (not isinstance(snapshot.fallback, PolicyPin) or snapshot.fallback == snapshot.policy))
            or type(snapshot.candidates) is not tuple or type(snapshot.observations) is not tuple
            or type(snapshot.stock_order) is not tuple or not all(_id(row) for row in snapshot.stock_order)
            or len(set(snapshot.stock_order)) != len(snapshot.stock_order)):
        raise ValueError("Invalid prediction campaign, budget, seed, policy, candidate menu or stock order")
    context = snapshot.context
    if (context is not None and (not isinstance(context, CampaignContext) or not _id(context.case_id)
                                or not _digest(context.plan_digest) or not _digest(context.feature_schema_digest)
                                or context.objective != "maximize_parity_passing_decode_tok_s")
            or snapshot.decision_id is not None and not _id(snapshot.decision_id)):
        raise ValueError("Invalid prediction case, plan, feature schema, objective or decision identity")
    menu = {}
    widths = set()
    for candidate in snapshot.candidates:
        _validate_candidate(candidate)
        if candidate.id in menu:
            raise ValueError("Duplicate prediction candidate")
        menu[candidate.id] = candidate
        widths.add(len(candidate.features))
    observed = set()
    receipts = set()
    for row in snapshot.observations:
        validate_observation(row)
        cid = row.candidate.id
        if cid in observed or row.receipt_digest in receipts or menu.get(cid, row.candidate) != row.candidate:
            raise ValueError("Observation duplicates an ID/receipt or conflicts with its pinned candidate")
        observed.add(cid)
        receipts.add(row.receipt_digest)
        widths.add(len(row.candidate.features))
    if len(widths) > 1 or len(observed) > snapshot.budget:
        raise ValueError("Inconsistent feature widths or observation count exceeds budget")
    return observed


class Registry:
    """Trusted code is registered outside Scheduler and looked up by exact immutable pin."""

    def __init__(self):
        self._entries: dict[PolicyPin, _Registration] = {}
        self._latest: dict[str, PolicyPin] = {}

    def add(self, method, revision, adapter, *, fit="passing"):
        pin = PolicyPin(method, revision)
        if pin in self._entries or not callable(adapter) or fit not in ("passing", "all_measured"):
            raise ValueError("Duplicate or invalid prediction policy registration")
        self._entries[pin] = _Registration(adapter, fit)
        self._latest[pin.method] = pin
        return pin

    def pin(self, method):
        return self._latest[method]

    def model(self, pin):
        try:
            return self._entries[pin]
        except KeyError as exc:
            raise AdapterUnavailable(f"Prediction policy {pin.method}@{pin.revision} is unavailable") from exc


def default_registry(**kwargs):
    from .prediction_models import default_registry as create_registry

    return create_registry(**kwargs)


def _worker(connection, adapter, request):
    with connection:
        try:
            choice = adapter(request)
            connection.send(("choice", choice))
        except Exception as exc:
            connection.send(("error", f"{type(exc).__name__}: {exc}"[:512]))


def _bounded(adapter, request, timeout_s):
    context = multiprocessing.get_context("spawn")
    receiver, sender = context.Pipe(duplex=False)
    process = context.Process(target=_worker, args=(sender, adapter, request), daemon=True)
    with receiver, sender:
        try:
            process.start()
        except (OSError, TypeError, ValueError, AttributeError) as exc:
            raise AdapterUnavailable("Cannot start the pinned prediction worker") from exc
        sender.close()
        try:
            if not receiver.poll(timeout_s):
                raise AdapterUnavailable("Prediction worker timed out")
            try:
                kind, answer = receiver.recv()
            except (EOFError, OSError) as exc:
                raise AdapterUnavailable("Prediction worker exited before returning a choice") from exc
            if kind == "error":
                raise AdapterUnavailable(answer)
            return answer
        finally:
            process.join(timeout=0.1)
            if process.is_alive():
                process.kill()
                process.join()
            process.close()


def choose(snapshot: Snapshot, registry: Registry, *, timeout_s=None) -> Decision:
    observed = validate_snapshot(snapshot)
    if timeout_s is not None and (not _number(timeout_s) or timeout_s <= 0):
        raise ValueError("A prediction worker timeout must be positive and finite")
    if len(observed) >= snapshot.budget:
        raise ValueError("Prediction budget exhausted")
    eligible = tuple(candidate for candidate in snapshot.candidates if candidate.id not in observed)
    if not eligible:
        raise ValueError("No untested prediction candidates remain")
    stock_rank = {cid: index for index, cid in enumerate(snapshot.stock_order)}
    features = tuple(candidate.features for candidate in eligible)
    snapshot_digest = digest_of(snapshot_document(snapshot))

    def run(pin):
        model = registry.model(pin)
        training = tuple(row for row in snapshot.observations if row.status == "measured"
                         and (model.fit == "all_measured" or row.parity))
        request = ModelInput(
            tuple(row.candidate.features for row in training), tuple(row.speed for row in training),
            features, snapshot.seed, tuple(stock_rank.get(row.id, -1) for row in eligible),
        )
        try:
            choice = model.adapter(request) if timeout_s is None else _bounded(model.adapter, request, timeout_s)
        except (AdapterUnavailable, ImportError, ArithmeticError, RuntimeError, ValueError) as exc:
            raise AdapterUnavailable(f"{pin.method}: {exc}"[:512]) from exc
        if (not isinstance(choice, ModelChoice) or type(choice.index) is not int
                or not 0 <= choice.index < len(eligible)
                or (choice.forecast is not None and not _number(choice.forecast))
                or (choice.score is not None and not _number(choice.score))
                or not isinstance(choice.reason, str) or len(choice.reason) > 512):
            raise AdapterUnavailable(f"{pin.method}: invalid prediction output")
        return Decision(eligible[choice.index], pin, snapshot_digest, choice.forecast, choice.score, choice.reason)

    try:
        return run(snapshot.policy)
    except AdapterUnavailable as exc:
        if snapshot.fallback is None:
            raise
        from dataclasses import replace

        return replace(run(snapshot.fallback), fallback_reason=str(exc))


def snapshot_document(snapshot):
    """Serialize the exact decision inputs, omitting unenrolled replay context."""
    document = asdict(snapshot)
    for field in ("context", "decision_id"):
        if document[field] is None:
            del document[field]
    return document


def _candidate_from_dict(document):
    return Candidate(document["id"], tuple(document["features"]), document["digest"])


def _observation_from_dict(document):
    return Observation(_candidate_from_dict(document["candidate"]), document["status"],
                       document["receipt_digest"], document["speed"], document["parity"])


def snapshot_from_dict(document):
    """Restore an immutable decision snapshot from its persisted JSON mapping."""
    context = document.get("context")
    snapshot = Snapshot(
        campaign_id=document["campaign_id"], budget=document["budget"], policy=PolicyPin(**document["policy"]),
        candidates=tuple(_candidate_from_dict(row) for row in document["candidates"]),
        observations=tuple(_observation_from_dict(row) for row in document["observations"]),
        seed=document["seed"], stock_order=tuple(document["stock_order"]),
        fallback=PolicyPin(**document["fallback"]) if document["fallback"] is not None else None,
        context=CampaignContext(**context) if context is not None else None,
        decision_id=document.get("decision_id"),
    )
    validate_snapshot(snapshot)
    return snapshot


def decision_document(decision):
    """Preserve the digest of legacy decisions and bind strategy when present."""
    return asdict(decision)


def _decision_from_dict(document):
    decision_type = AdaptiveDecision if "strategy" in document else Decision
    return decision_type(
        **{**document, "candidate": _candidate_from_dict(document["candidate"]), "pin": PolicyPin(**document["pin"])}
    )
