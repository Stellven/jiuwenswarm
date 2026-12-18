"""Batch forecasts for matrix policies. Single-choice replay stays on its original adapters."""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from importlib.metadata import PackageNotFoundError

from .prediction import AdapterUnavailable, ModelInput, default_registry, digest_of
from .prediction_adaptive import AdaptivePrediction, METHODS
from . import prediction_ridge
from .prediction_models import _file_digest


@dataclass(frozen=True)
class ModelScores:
    forecasts: tuple[float, ...]
    acquisition: tuple[float, ...] | None = None


def _arrays(request):
    import numpy as np

    return tuple(np.asarray(value, dtype=np.float64) for value in (request.x, request.y, request.candidates))


def additive(request):
    import numpy as np

    x, y, candidates = _arrays(request)
    center = x.mean(axis=0)
    x = x - center
    coef = np.linalg.solve(x.T @ x + np.eye(x.shape[1]), x.T @ (y - y.mean()))
    return ModelScores(tuple(map(float, y.mean() + (candidates - center) @ coef)))


def quadratic_ridge(request):
    import numpy as np

    x, y, candidates = _arrays(request)
    center = x.mean(axis=0)
    x, candidates = x - center, candidates - center
    width = x.shape[1]
    gram = (1.0 + x @ x.T / width) ** 2
    beta = np.linalg.solve(gram + np.eye(len(x)), y - y.mean())
    return ModelScores(tuple(map(float, y.mean() + (1.0 + candidates @ x.T / width) ** 2 @ beta)))


def botorch(request, categorical_dims):
    import torch
    from botorch.acquisition.analytic import LogExpectedImprovement
    from botorch.fit import fit_gpytorch_mll
    from botorch.models import MixedSingleTaskGP, SingleTaskGP
    from botorch.models.transforms.outcome import Standardize
    from gpytorch.mlls import ExactMarginalLogLikelihood

    torch.set_num_threads(1)
    x = torch.tensor(request.x, dtype=torch.float64)
    target = torch.tensor(request.y, dtype=torch.float64).unsqueeze(-1)
    candidates = torch.tensor(request.candidates, dtype=torch.float64)
    with torch.random.fork_rng(devices=[]):
        torch.random.default_generator.manual_seed(request.seed)
        if categorical_dims:
            model = MixedSingleTaskGP(x, target, cat_dims=list(categorical_dims), outcome_transform=Standardize(m=1))
        else:
            model = SingleTaskGP(x, target, outcome_transform=Standardize(m=1))
        fit_gpytorch_mll(ExactMarginalLogLikelihood(model.likelihood, model),
                         optimizer_kwargs={"options": {"maxiter": 60}})
        with torch.no_grad():
            forecasts = model.posterior(candidates).mean.flatten()
            scores = LogExpectedImprovement(model, best_f=target.max())(candidates.unsqueeze(1))
    return ModelScores(tuple(forecasts.tolist()), tuple(scores.tolist()))


def tabpfn(request, checkpoint, checkpoint_sha256):
    if not checkpoint or not checkpoint_sha256:
        raise AdapterUnavailable("TabPFN requires an explicitly pinned local checkpoint")
    if _file_digest(checkpoint) != checkpoint_sha256:
        raise AdapterUnavailable("TabPFN checkpoint digest mismatch")
    os.environ.update(HF_HUB_OFFLINE="1", TABPFN_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
    import torch
    from tabpfn import TabPFNRegressor

    torch.set_num_threads(2)
    x, y, candidates = _arrays(request)
    model = TabPFNRegressor(model_path=Path(checkpoint), device="cpu", n_jobs=1, n_estimators=4, random_state=42)
    return ModelScores(tuple(map(float, model.fit(x, y).predict(candidates))))


def score_matrix(method, request: ModelInput, method_adapter) -> ModelScores:
    """Fit once against the released training prefix and forecast the complete eligible menu."""
    if method == "additive":
        return additive(request)
    if method == "quadratic_ridge":
        return quadratic_ridge(request)
    if method == "botorch":
        return botorch(request, method_adapter.categorical_dims)
    if method == "tabpfn":
        return tabpfn(request, method_adapter.checkpoint, method_adapter.checkpoint_sha256)
    if hasattr(method_adapter, "score_matrix"):
        return method_adapter.score_matrix(request)
    raise AdapterUnavailable(f"No batch adapter is registered for {method}")


def adaptive_context(context):
    methods, incumbent = context["methods"], context.get("incumbent_method")
    generated = "generated_candidate" in context
    if generated:
        from . import matrix_discovery, matrix_program

        if (not isinstance(methods, list) or methods.count(matrix_program.METHOD) != 1
                or "stock" not in methods or incumbent not in methods):
            raise ValueError("An isolated generated trial requires explicit methods, incumbent and Stock")
        native = [method for method in methods if method != matrix_program.METHOD]
    else:
        native = methods
    if (not isinstance(methods, list)
            or (methods != ["stock"] and not 2 <= len(methods) <= len(METHODS) + int(generated))
            or any(method not in METHODS for method in native) or len(set(methods)) != len(methods)
            or incumbent is not None and incumbent not in methods):
        raise ValueError("Matrix prediction requires distinct approved methods and an approved incumbent")
    checkpoint = os.getenv("RSI_TABPFN_CHECKPOINT") if "tabpfn" in methods else None
    checkpoint_sha256 = os.getenv("RSI_TABPFN_CHECKPOINT_SHA256") if checkpoint else None
    registry = default_registry(categorical_dims=(), checkpoint=checkpoint, checkpoint_sha256=checkpoint_sha256)
    if "quadratic_ridge" in methods:
        try:
            prediction_ridge.register(registry)
        except PackageNotFoundError:
            registry.add("quadratic_ridge", digest_of({
                "numpy": None, "source_sha256": _file_digest(prediction_ridge.__file__),
            }), prediction_ridge.choose)
    adaptive = AdaptivePrediction(registry, native, incumbent, checkpoint=checkpoint,
                                  checkpoint_sha256=checkpoint_sha256)
    if generated:
        # Extend only this matrix controller. The historical engine controller and its
        # dependency allowlist stay byte-pinned for replay.
        matrix_discovery.register(context, registry)
        adaptive.policies = {method: registry.pin(method) for method in methods}
        adaptive.pin = registry.add("matrix_generated", digest_of({
            "base": adaptive.pin.revision, "methods": [(m, p.revision) for m, p in adaptive.policies.items()],
        }), registry.model(adaptive.pin).adapter)
    return registry, adaptive
