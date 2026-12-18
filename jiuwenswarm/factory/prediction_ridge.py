"""RSI challenger: regularized quadratic effects over launch-time features."""

from __future__ import annotations

import hashlib
import json
import platform
from importlib.metadata import version
from pathlib import Path

from .prediction import ModelChoice, ModelInput, PolicyPin, Registry

METHOD = "quadratic_ridge"
REFERENCE = "https://scikit-learn.org/1.9/modules/kernel_ridge.html"
HYPOTHESIS = (
    "Joint speculation-family and runtime-width effects predict passing decode throughput "
    "better than independent effects at the same pick budget."
)


def choose(request: ModelInput) -> ModelChoice:
    if len(request.y) < 2:
        return ModelChoice(0, reason="quadratic ridge needs two passing observations")

    import numpy as np

    x, y, candidates = (np.asarray(values, dtype=np.float64) for values in (
        request.x, request.y, request.candidates,
    ))
    feature_center = x.mean(axis=0)
    x = x - feature_center
    candidates = candidates - feature_center
    width = x.shape[1]
    if not width:
        return ModelChoice(0, float(y.mean()), reason="quadratic ridge has no variable features")

    # K(x, z) = (1 + x.z / d)^2 includes pairwise feature products without materializing them.
    gram = (1.0 + x @ x.T / width) ** 2
    beta = np.linalg.solve(gram + np.eye(len(x)), y - y.mean())
    forecast = y.mean() + (1.0 + candidates @ x.T / width) ** 2 @ beta
    index = int(np.argmax(np.round(forecast, 8)))
    return ModelChoice(index, float(forecast[index]), reason="highest quadratic ridge forecast")


def register(registry: Registry) -> tuple[PolicyPin, dict]:
    """Register the adapter for evaluation and return its pinned source and runtime evidence."""
    manifest = {
        "method": METHOD,
        "reference": REFERENCE,
        "implementation": "independent NumPy implementation",
        "reference_license": "BSD-3-Clause",
        "hypothesis": HYPOTHESIS,
        "objective": "parity-passing decode throughput",
        "fit": "passing",
        "features": "launch-time numeric features",
        "formula": "(1 + centered_dot / feature_count)^2",
        "alpha": 1.0,
        "training_cost": "O(n^3 + n^2*d) time and O(n^2) kernel space",
        "python": platform.python_version(),
        "numpy": version("numpy"),
        "platform": platform.platform(),
        "source_sha256": hashlib.sha256(Path(__file__).read_bytes()).hexdigest(),
    }
    revision = hashlib.sha256(json.dumps(manifest, sort_keys=True).encode()).hexdigest()
    registry.add(METHOD, revision, choose, fit="passing")
    return PolicyPin(METHOD, revision), manifest
