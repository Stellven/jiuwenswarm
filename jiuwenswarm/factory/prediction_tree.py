"""Interpret a bounded tree ensemble definition as a prediction CC adapter."""

from __future__ import annotations

import hashlib
import math
import platform
import random
from dataclasses import asdict, dataclass
from pathlib import Path

from .prediction import AdapterUnavailable, ModelChoice, ModelInput, PolicyPin, Registry, digest_of

METHOD = "tree_ensemble"
FIT = "passing"
MAX_ROWS = 128
MAX_FEATURES = 64
MAX_CANDIDATES = 512


@dataclass(frozen=True)
class TreeDefinition:
    trees: int
    max_depth: int
    min_leaf: int
    feature_fraction: str

    def __post_init__(self) -> None:
        if (
            type(self.trees) is not int or not 4 <= self.trees <= 16
            or type(self.max_depth) is not int or not 1 <= self.max_depth <= 4
            or type(self.min_leaf) is not int or not 1 <= self.min_leaf <= 4
            or self.feature_fraction not in ("half", "all")
        ):
            raise ValueError("Invalid bounded tree ensemble definition")


@dataclass(frozen=True)
class Split:
    feature: int
    threshold: float
    left: Node
    right: Node


Node = Split | float


def _tree(rows, feature_count, definition, rng, depth) -> Node:
    count = len(rows)
    total = math.fsum(y for _, y in rows)
    mean = total / count
    if depth == definition.max_depth or count < 2 * definition.min_leaf:
        return mean

    # Maximizing the between-leaf sum of squares minimizes squared error.
    indices = range(feature_count)
    if definition.feature_fraction == "half":
        indices = sorted(rng.sample(indices, (feature_count + 1) // 2))
    best_gain, best_split = 0.0, None
    for column in indices:
        ordered = sorted(rows, key=lambda row: row[0][column])
        left_total = 0.0
        for index, (features, y) in enumerate(ordered[:-1], 1):
            left_total += y
            right_count = count - index
            left_value, right_value = features[column], ordered[index][0][column]
            if min(index, right_count) < definition.min_leaf or left_value == right_value:
                continue
            contrast = left_total / index - (total - left_total) / right_count
            gain = (index * right_count / count) * contrast**2
            if gain > best_gain:
                threshold = left_value / 2 + right_value / 2
                if threshold >= right_value or threshold < left_value:
                    threshold = left_value
                best_gain, best_split = gain, (column, threshold, ordered[:index], ordered[index:])
    if best_split is None:
        return mean
    column, threshold, left, right = best_split
    return Split(column, threshold, _tree(left, feature_count, definition, rng, depth + 1),
                 _tree(right, feature_count, definition, rng, depth + 1))


def _forecast(node: Node, features: tuple[float, ...]) -> float:
    while isinstance(node, Split):
        node = node.left if features[node.feature] <= node.threshold else node.right
    return node


@dataclass(frozen=True)
class TreeEnsemble:
    definition: TreeDefinition

    def __call__(self, request: ModelInput) -> ModelChoice:
        count = len(request.y)
        if (
            count != len(request.x) or count > MAX_ROWS
            or not 0 < len(request.candidates) <= MAX_CANDIDATES
            or not 0 < len(request.candidates[0]) <= MAX_FEATURES
        ):
            raise AdapterUnavailable("Tree ensemble request exceeds its registered limits")
        if count < 2:
            ranked = [(rank, index) for index, rank in enumerate(request.stock_ranks) if rank >= 0]
            if len(ranked) != len(request.candidates):
                raise AdapterUnavailable("Tree ensemble cold start requires the complete Stock order")
            return ModelChoice(min(ranked)[1], reason="Tree ensemble cold start uses Stock order")

        # Normalize targets so fitting and averaging stay finite for large observations.
        scale = max(abs(y) for y in request.y)
        rows = tuple(zip(request.x, (y / scale for y in request.y), strict=True))
        feature_count = len(request.candidates[0])
        rng = random.Random(request.seed)
        forest = tuple(_tree(rng.choices(rows, k=count), feature_count, self.definition, rng, 0)
                       for _ in range(self.definition.trees))
        forecasts = tuple(math.fsum(_forecast(tree, candidate) for tree in forest) / len(forest) * scale
                          for candidate in request.candidates)
        index = max(range(len(forecasts)), key=lambda i: round(forecasts[i], 8))
        return ModelChoice(index, forecasts[index], reason="Highest bounded tree ensemble forecast")


def registration(definition: TreeDefinition) -> tuple[PolicyPin, dict]:
    manifest = {
        "method": METHOD,
        "definition": asdict(definition),
        "implementation": "Independent seeded bagged regression trees using the Python standard library",
        "reference": {"url": "https://doi.org/10.1023/A:1010933404324", "revision": "2001 publication",
                      "reuse": "Method reference. No upstream source or checkpoint copied."},
        "fit": FIT,
        "features": "Launch-time numeric features",
        "checkpoint": None,
        "limits": {"fit_rows": MAX_ROWS, "features": MAX_FEATURES, "candidates": MAX_CANDIDATES},
        "compute": "At most 16 trees, depth 4, with sorted feature splits and seeded bootstrap sampling",
        "python": platform.python_version(),
        "python_implementation": platform.python_implementation(),
        "platform": platform.platform(),
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    return PolicyPin(METHOD, digest_of(manifest)), manifest


def register(registry: Registry, document: dict) -> PolicyPin:
    """Accept only the exact definition, source and runtime recorded by the author."""
    if not isinstance(document, dict) or set(document) != {"pin", "manifest"}:
        raise ValueError("Invalid tree ensemble registration")
    manifest = document["manifest"]
    if not isinstance(manifest, dict) or not isinstance(manifest.get("definition"), dict):
        raise ValueError("Missing tree ensemble definition")
    try:
        definition = TreeDefinition(**manifest["definition"])
    except TypeError as exc:
        raise ValueError("Invalid tree ensemble definition fields") from exc
    pin, expected = registration(definition)
    if digest_of(document) != digest_of({"pin": asdict(pin), "manifest": expected}):
        raise ValueError("Tree ensemble registration differs from the sealed definition or environment")
    return registry.add(pin.method, pin.revision, TreeEnsemble(definition), fit=FIT)
