"""Trusted execution of RSI-authored numeric prediction CCs. No model-supplied code."""
from __future__ import annotations

from dataclasses import dataclass
from statistics import fmean
from urllib.parse import urlsplit

from . import cc_factory_program as program
from . import matrix_prediction_models as batch
from .prediction import AdapterUnavailable, ModelChoice, _number
from .prediction_models import stock

METHOD = "rsi_generated"
FORECASTS = {"additive": batch.additive, "quadratic_ridge": batch.quadratic_ridge}
INPUTS = (*FORECASTS, "mean", "min_speed", "max_speed", "count")
OPERATORS = ("add", "sub", "mul", "div", "min", "max")
GRAMMAR = {
    "definition": {"hypothesis": "falsifiable claim", "source": {
        "url": "https URL", "revision": "source revision", "license": "reuse constraints",
    }, "forecast": "numeric expression predicting parity-passing decode tok/s"},
    "expression": "One-key JSON object. get takes [input_name], value a finite number, "
                  "each binary operator [left_expression,right_expression]. Include a forecast input.",
    "inputs": INPUTS, "operators": OPERATORS, "max_nodes": 31, "max_depth": 6,
    "max_absolute_constant": 2**53, "max_text_length": 512,
}


def validate(definition):
    """Accept only a numeric subset of the CC Factory fixture language."""
    if not isinstance(definition, dict) or set(definition) != {"hypothesis", "source", "forecast"}:
        raise ValueError("Expected hypothesis, source and forecast")
    source = definition["source"]
    if (not isinstance(source, dict) or set(source) != {"url", "revision", "license"}
            or any(not isinstance(s, str) or not s.strip() or len(s) > GRAMMAR["max_text_length"]
                   for s in (definition["hypothesis"], *source.values()))):
        raise ValueError("A bounded hypothesis and cited source with reuse constraints are required")
    url = urlsplit(source["url"])
    if url.scheme != "https" or not url.hostname or url.username is not None:
        raise ValueError("Expected a public HTTPS source citation")
    used = set()
    remaining = GRAMMAR["max_nodes"]

    def visit(node, depth):
        nonlocal remaining
        remaining -= 1
        if remaining < 0 or depth > GRAMMAR["max_depth"] or not isinstance(node, dict) or len(node) != 1:
            raise ValueError("Invalid or over-budget forecast expression")
        op, args = next(iter(node.items()))
        if op == "get" and isinstance(args, list) and len(args) == 1 and args[0] in INPUTS:
            used.add(args[0])
        elif op == "value" and _number(args) and abs(args) <= GRAMMAR["max_absolute_constant"]:
            return
        elif op in OPERATORS and isinstance(args, list) and len(args) == 2:
            for child in args:
                visit(child, depth + 1)
        else:
            raise ValueError("Unsupported prediction expression or argument")

    visit(definition["forecast"], 0)
    models = tuple(name for name in FORECASTS if name in used)
    if not models:
        raise ValueError("A forecast input is required")
    return models


@dataclass(frozen=True)
class ForecastProgram:
    definition: dict

    def score_matrix(self, request):
        models = validate(self.definition)
        if (not 1 <= len(request.y) == len(request.x) <= 512
                or not 1 <= len(request.candidates) <= 4096):
            raise AdapterUnavailable("Prediction CC exceeds its training or menu bound")
        scores = {name: FORECASTS[name](request).forecasts for name in models}
        stats = {"mean": fmean(request.y), "min_speed": min(request.y),
                 "max_speed": max(request.y), "count": len(request.y)}
        forecasts = tuple(program.evaluate(self.definition["forecast"], {
            **stats, **{name: values[i] for name, values in scores.items()},
        }) for i in range(len(request.candidates)))
        if not all(_number(x) and x > 0 for x in forecasts):
            raise AdapterUnavailable("Expected positive finite throughput forecasts")
        return batch.ModelScores(forecasts)

    def __call__(self, request):
        if not request.y:
            return stock(request)
        forecasts = self.score_matrix(request).forecasts
        best = max(range(len(forecasts)), key=lambda i: round(forecasts[i], 8))
        return ModelChoice(best, forecasts[best], reason="Highest RSI prediction CC forecast")
