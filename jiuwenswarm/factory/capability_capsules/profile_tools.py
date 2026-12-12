"""Read-only diagnostics for CUDA decode captures."""
import hashlib
import json
import math
import re
import sys
from pathlib import Path


def read_profile(value):
    return json.loads(Path(value).read_text()) if isinstance(value, str) else value


def op_key(row):
    shape = row["shape"]
    if (not isinstance(row["op"], str) or not row["op"] or not isinstance(shape, list)
            or not shape or any(type(n) is not int or n <= 0 for n in shape)):
        raise ValueError("Expected a nonempty operation name and positive integer shape")
    return row["op"], tuple(shape)


def timings(profile):
    rates = {}
    for row in profile.get("operations", profile.get("top_ops", [])):
        rate = row["gpu_us_per_token"]
        if type(rate) not in (int, float) or not math.isfinite(rate) or rate < 0:
            raise ValueError("Expected finite nonnegative GPU microseconds per token")
        key = op_key(row)
        rates[key] = rates.get(key, 0) + rate
    if not rates:
        raise ValueError("No operation timings")
    return rates


def analyze_profile(value):
    profile = read_profile(value)
    router = {"SOFT_MAX", "ARGSORT", "GET_ROWS", "SUM_ROWS", "CLAMP", "DIV"}
    tagged = {op_key(row): row["existing_fusion"] for row in profile.get("fusion_candidates", [])}
    result = []
    for rank, (key, rate) in enumerate(sorted(timings(profile).items(), key=lambda item: -item[1]), 1):
        op, shape = key
        fusion = tagged.get(key, "+" in op)
        parts = set(op.split("+"))
        partial = op == "RMS_NORM+MUL" or (router <= parts and "MUL_MAT" not in parts)
        state = "partially_fused" if partial else ("fused" if fusion else "untouched")
        result.append({"rank": rank, "op": op, "shape": shape, "gpu_us_per_token": rate, "state": state})
    return result[:20]


def verify_op_delta(before, after, targets, replacements=None, regression_pct=0):
    before, after = read_profile(before), read_profile(after)
    if not targets or type(regression_pct) not in (float, int) or not 0 <= regression_pct <= 100:
        raise ValueError("Provide target operations and regression_pct in 0..100")
    for key in ("gpu", "generated_tokens", "decode_steps", "workload_sha256"):
        if before.get(key) != after.get(key):
            raise ValueError(f"Capture settings differ: {key}")
    left, right = timings(before), timings(after)
    target_keys = {op_key(row) for row in targets}
    replacement_keys = {op_key(row) for row in (replacements or [])}
    if target_keys - left.keys() or replacement_keys - right.keys():
        raise ValueError("A declared target or replacement is missing from its capture")
    if replacement_keys & (left.keys() - target_keys):
        raise ValueError("A replacement overlaps an unrelated baseline operation")
    # A disappeared row could have fallen below a top-k threshold.
    missing_targets = target_keys - right.keys()
    exhaustive = "operations" in before and "operations" in after
    accounted = not missing_targets or (bool(replacement_keys) and exhaustive)
    old_cost = sum(left[key] for key in target_keys)
    new_cost = sum(right[key] for key in (target_keys | replacement_keys) & right.keys())
    others = left.keys() - target_keys
    missing = sorted(others - right.keys())
    unexpected = sorted(right.keys() - left.keys() - replacement_keys)
    regressions = [
        {"op": op, "shape": shape, "before": left[op, shape], "after": right[op, shape]}
        for op, shape in sorted(others & right.keys())
        if right[op, shape] > left[op, shape] * (1 + regression_pct / 100)
    ]
    return {
        "passed": exhaustive and accounted and new_cost < old_cost and not (missing or unexpected or regressions),
        "complete_capture": exhaustive,
        "target_accounted": accounted,
        "before_gpu_us_per_token": old_cost,
        "after_gpu_us_per_token": new_cost if accounted else None,
        "missing_count": len(missing), "missing": missing[:8],
        "unexpected_count": len(unexpected), "unexpected": unexpected[:8],
        "regression_count": len(regressions), "regressions": regressions[:8],
    }


def locate_anchors(repository, anchors):
    if not isinstance(anchors, list) or not 1 <= len(anchors) <= 12:
        raise ValueError("Provide 1..12 CUDA identifiers")
    if any(not isinstance(name, str) or not re.fullmatch(r"[A-Za-z_]\w*", name, re.ASCII)
           for name in anchors):
        raise ValueError("Anchors must be exact CUDA identifiers")
    root = Path(repository).resolve(strict=True)
    cuda = (root / "ggml/src/ggml-cuda").resolve(strict=True)
    if not cuda.is_relative_to(root):
        raise ValueError("CUDA source escapes the repository")
    pattern = re.compile(r"\b(" + "|".join(dict.fromkeys(anchors)) + r")\b")
    matches = {name: [] for name in anchors}
    counts = dict.fromkeys(anchors, 0)
    for path in sorted(cuda.rglob("*")):
        if path.suffix not in {".cu", ".cuh", ".cpp", ".h", ".hpp"} or path.is_symlink():
            continue
        if not path.is_file():
            continue
        data = path.read_bytes()
        digest = hashlib.sha256(data).hexdigest()
        for number, line in enumerate(data.decode(errors="replace").splitlines(), 1):
            for name in dict.fromkeys(pattern.findall(line)):
                counts[name] += 1
                if len(matches[name]) < 3:
                    matches[name].append({"path": str(path.relative_to(root)), "line": number, "sha256": digest})
    return {name: {"matches": matches[name], "count": counts[name]} for name in anchors}


def dispatch_delta(values):
    return {"verification": verify_op_delta(**values)}


def serve(dispatch):
    try:
        request = json.load(sys.stdin)
        values = dict(request["inputs"])
        for key in ("profile", "before", "after"):
            if key in values and not isinstance(values[key], dict):
                raise ValueError(f"{key} must be a profile JSON object")
        if "repository" in values:
            resource = request.get("resources", {}).get(values["repository"], {})
            if resource.get("kind") != "workspace":
                raise ValueError("A host-bound workspace handle is required")
            values["repository"] = resource["path"]
        result = {"outcome": "ok", "outputs": dispatch(request["capability"], values)}
        if len(json.dumps(result).encode()) > 8192:
            raise ValueError("Select fewer CUDA anchors or smaller operation groups")
    except (AttributeError, IndexError, KeyError, OSError, OverflowError, TypeError, ValueError) as exc:
        result = {"outcome": "error", "error": {"code": "invalid_evidence", "message": str(exc)[:600]}}
    print(json.dumps(result))
