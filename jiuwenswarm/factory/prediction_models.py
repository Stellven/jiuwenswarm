"""Built-in Factory prediction methods with versioned model and runtime pins."""
from __future__ import annotations

import hashlib
import os
import platform
from dataclasses import dataclass
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path

from .prediction import AdapterUnavailable, ModelChoice, ModelInput, Registry, digest_of


def stock(request: ModelInput) -> ModelChoice:
    """Preserve the declared Stock order across a changing eligible menu."""
    ranked = [(rank, index) for index, rank in enumerate(request.stock_ranks) if rank >= 0]
    if len(ranked) != len(request.candidates) or not ranked:
        raise AdapterUnavailable("Stock order must cover every eligible candidate")
    return ModelChoice(min(ranked)[1], reason="First eligible candidate in Stock order")


def _rank(scores, forecasts, count, reason):
    import numpy as np

    scores = np.asarray(scores).reshape(-1)
    forecasts = np.asarray(forecasts).reshape(-1)
    if (len(scores) != count or len(forecasts) != count
            or not np.isfinite(scores).all() or not np.isfinite(forecasts).all()):
        raise AdapterUnavailable("Model returned invalid scores or forecasts")
    index = int(np.argmax(np.round(scores, 8)))
    return ModelChoice(index, float(forecasts[index]), float(scores[index]), reason)


def additive(request: ModelInput) -> ModelChoice:
    if not request.y:
        return ModelChoice(0, reason="Exploratory choice before the first usable observation")
    import numpy as np

    x, y, candidates = (np.asarray(value, dtype=float)
                        for value in (request.x, request.y, request.candidates))
    center = x.mean(axis=0)
    centered = x - center
    # Leave the intercept unpenalized, as in the Run 6 additive model.
    coef = np.linalg.solve(centered.T @ centered + np.eye(x.shape[1]), centered.T @ (y - y.mean()))
    scores = y.mean() + (candidates - center) @ coef
    return _rank(scores, scores, len(candidates), "Highest additive ridge forecast")


@dataclass(frozen=True)
class BoTorch:
    categorical_dims: tuple[int, ...]

    def __call__(self, request: ModelInput) -> ModelChoice:
        import torch
        from botorch.acquisition.analytic import LogExpectedImprovement
        from botorch.fit import fit_gpytorch_mll
        from botorch.models import MixedSingleTaskGP, SingleTaskGP
        from botorch.models.transforms.outcome import Standardize
        from gpytorch.mlls import ExactMarginalLogLikelihood

        if not request.y:
            return ModelChoice(0, reason="Exploratory choice before the first usable observation")
        if any(dim >= len(request.x[0]) for dim in self.categorical_dims):
            raise ValueError("Categorical feature index is outside the pinned schema")
        torch.set_num_threads(1)
        x = torch.tensor(request.x, dtype=torch.float64)
        target = torch.tensor(request.y, dtype=torch.float64).unsqueeze(-1)
        candidates = torch.tensor(request.candidates, dtype=torch.float64)
        with torch.random.fork_rng(devices=[]):
            torch.random.default_generator.manual_seed(request.seed)
            if self.categorical_dims:
                model = MixedSingleTaskGP(x, target, cat_dims=list(self.categorical_dims),
                                          outcome_transform=Standardize(m=1))
            else:
                model = SingleTaskGP(x, target, outcome_transform=Standardize(m=1))
            fit_gpytorch_mll(ExactMarginalLogLikelihood(model.likelihood, model),
                             optimizer_kwargs={"options": {"maxiter": 60}})
            with torch.no_grad():
                forecasts = model.posterior(candidates).mean.flatten().numpy()
                scores = LogExpectedImprovement(model, best_f=target.max())(candidates.unsqueeze(1)).numpy()
        return _rank(scores, forecasts, len(candidates), "Highest BoTorch log expected improvement")


def _file_digest(path):
    with Path(path).open("rb") as file:
        return hashlib.file_digest(file, "sha256").hexdigest()


@dataclass(frozen=True)
class TabPFN:
    checkpoint: str | None
    checkpoint_sha256: str | None

    def __call__(self, request: ModelInput) -> ModelChoice:
        if not self.checkpoint or not self.checkpoint_sha256:
            raise AdapterUnavailable("TabPFN requires an explicitly pinned local checkpoint")
        try:
            checkpoint_digest = _file_digest(self.checkpoint)
        except OSError as exc:
            raise AdapterUnavailable("Cannot read the pinned TabPFN checkpoint") from exc
        if checkpoint_digest != self.checkpoint_sha256:
            raise AdapterUnavailable("TabPFN checkpoint digest mismatch")
        os.environ.update(HF_HUB_OFFLINE="1", TABPFN_DISABLE_TELEMETRY="1", DO_NOT_TRACK="1")
        import numpy as np
        import torch
        from tabpfn import TabPFNRegressor

        if len(request.y) < 2:
            return ModelChoice(0, reason="Two usable observations required. Exploratory choice.")
        torch.set_num_threads(2)
        model = TabPFNRegressor(
            model_path=Path(self.checkpoint), device="cpu", n_jobs=1, n_estimators=4, random_state=42,
        )
        scores = model.fit(np.asarray(request.x), np.asarray(request.y)).predict(np.asarray(request.candidates))
        return _rank(scores, scores, len(request.candidates), "Highest TabPFN regression forecast")


def _runtime(distributions):
    versions = {"python": platform.python_version(), "platform": platform.platform()}
    for name in distributions:
        try:
            versions[name] = version(name)
        except PackageNotFoundError:
            versions[name] = None
    return versions


def default_registry(*, archive_fit=False, categorical_dims=(0,), checkpoint=None, checkpoint_sha256=None):
    """Register available code even when its optional runtime is unavailable.

    A missing dependency or checkpoint is recorded at invocation, with no
    substitution except a Scheduler fallback explicitly pinned in the snapshot.
    """
    if (type(categorical_dims) is not tuple
            or any(type(dim) is not int or dim < 0 for dim in categorical_dims)
            or len(set(categorical_dims)) != len(categorical_dims)):
        raise ValueError("Categorical dimensions must be distinct nonnegative column indices")
    if (checkpoint is None) != (checkpoint_sha256 is None):
        raise ValueError("TabPFN requires both a checkpoint path and its expected SHA-256")
    if checkpoint_sha256 is not None and (
        not isinstance(checkpoint_sha256, str) or len(checkpoint_sha256) != 64
        or any(char not in "0123456789abcdef" for char in checkpoint_sha256)
    ):
        raise ValueError("Invalid TabPFN checkpoint digest")

    checkpoint_path = os.fspath(Path(checkpoint).resolve()) if checkpoint is not None else None
    fit = "all_measured" if archive_fit else "passing"
    source_digest = _file_digest(__file__)
    registry = Registry()

    def add(method, adapter, dependencies=(), **options):
        model_fit = "passing" if method == "stock" else fit
        pin = digest_of({"method": method, "source": source_digest, "fit": model_fit,
                         "runtime": _runtime(dependencies), "configuration": options})
        registry.add(method, pin, adapter, fit=model_fit)

    add("stock", stock)
    add("additive", additive, ("numpy",))
    add("botorch", BoTorch(categorical_dims), ("numpy", "torch", "botorch", "gpytorch", "scipy"),
        categorical_dims=categorical_dims)
    add("tabpfn", TabPFN(checkpoint_path, checkpoint_sha256),
        ("numpy", "torch", "tabpfn", "scikit-learn", "scipy"), checkpoint_sha256=checkpoint_sha256)
    return registry

