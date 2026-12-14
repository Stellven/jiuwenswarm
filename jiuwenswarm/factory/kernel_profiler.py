"""Opt-in decode profiles with explicit timing and counter provenance."""

from __future__ import annotations

from collections import defaultdict
import csv
from dataclasses import dataclass
from functools import lru_cache
import json
import math
import os
from pathlib import Path
import re
import shutil

from .targets import hardware_spec

SCHEMA = "factory.kernel-profile/1"
FILENAME = "kernel-profile.json"
MAX_BYTES = 128 * 1024
PROFILE_OPTIONS = {"profile_tier", "kernel_profile"}
TIERS = ("none", "tier3a", "tier3b", "auto")

# The slot IDs also match the directory names of the owning CCs.
TARGETS = {
    "MUL_MAT_ID": ("backend.build_moe_block_fuser", "moe_block_fuser"),
    "SSM_SCAN": ("backend.build_mamba_block_fuser", "mamba_block_fuser"),
    "SSM_CONV": ("backend.build_mamba_block_fuser", "mamba_block_fuser"),
    "FLASH_ATTN": ("engine.gpu_kernel_lab", "flash_attention"),
    "ROPE": ("engine.gpu_kernel_lab", "rope"),
    "ATTENTION": ("engine.gpu_kernel_lab", "flash_attention"),
    "RMS_NORM": ("backend.build_between_kernel_fuser", "between_kernel_fuser"),
    "QUANTIZE": ("backend.build_quantized_matmul_kernel", "quantized_matmul_kernel"),
    "MUL_MAT": ("backend.build_quantized_matmul_kernel", "quantized_matmul_kernel"),
    "LAUNCH": ("backend.build_cuda_graph_pipeline", "cuda_graph_pipeline"),
    "FUSE": ("backend.build_between_kernel_fuser", "between_kernel_fuser"),
}
OP_PATTERNS = (
    ("MUL_MAT_ID", r"mul_mat_id|(?:mul_mat|mmvq|mmq)\w*[_<](?:id|moe)\b|topk_moe|moe_weighted"),
    ("SSM_SCAN", r"ssm_scan|selective_scan"),
    ("SSM_CONV", r"ssm_conv|causal_conv"),
    ("FLASH_ATTN", r"flash_att|fattn|flash_fwd|\bgqa\b"),
    ("ROPE", r"\brope|_rope"),
    ("RMS_NORM", r"rms_norm"),
    ("QUANTIZE", r"quantize_q|quantize_mmq"),
    ("ATTENTION", r"soft_max|softmax"),
    ("MUL_MAT", r"mul_mat|gem[vm]|\bmmq\b"),
)


def profile_tier(*settings):
    """Read the first explicit policy. An explicit none overrides inherited opt-in."""
    for source in settings:
        if not isinstance(source, dict) or not PROFILE_OPTIONS.intersection(source):
            continue
        flag = source.get("kernel_profile")
        tier = source.get("profile_tier", "auto" if flag is True else "none")
        if (tier not in TIERS or "kernel_profile" in source
                and (type(flag) is not bool or flag != (tier != "none"))):
            raise ValueError("Invalid kernel_profile/profile_tier policy")
        return tier
    return "none"


def profiling_admin_only(params=Path("/proc/driver/nvidia/params")):
    try:
        status = re.search(r"^RmProfilingAdminOnly:\s*([01])\s*$", Path(params).read_text(), re.M)
    except OSError:
        return None
    return bool(int(status[1])) if status else None


def profiler_tools(tier, *, params=Path("/proc/driver/nvidia/params"), which=shutil.which):
    if tier == "none":
        return []
    tools = []
    if tier in ("auto", "tier3b") and profiling_admin_only(params) is False and (ncu := which("ncu")):
        tools.append(("ncu", ncu))
    if nsys := which("nsys"):
        tools.append(("nsys", nsys))
    return tools


@dataclass(frozen=True)
class Kernel:
    name: str
    op_type: str
    calls: float
    total_us: float
    dram_bytes: float | None = None


@dataclass
class Capture:
    tier: str
    kernels: list[Kernel]
    tokens: int
    launches: float | None = None
    launch_us: float | None = None
    graph_active: bool | None = None
    decode_us: float | None = None
    device_count: int = 1


def op_type(name):
    lowered = name.lower()
    for op, pattern in OP_PATTERNS:
        if re.search(pattern, lowered):
            return op
    return "OTHER"


def _csv_rows(output, first_column):
    lines = output.splitlines()
    for index, line in enumerate(lines):
        if line.lstrip('"').startswith(first_column):
            return csv.DictReader(line for line in lines[index:] if line.strip() and not line.startswith("=="))
    return ()


def _number(value):
    return float(value.replace(",", ""))


def parse_nsys(output):
    """Parse cuda_gpu_kern_sum CSV from a decode-scoped capture."""
    rows = []
    for row in _csv_rows(output, "Time (%)"):
        if not (name := row.get("Name")):
            continue
        duration = _number(row["Total Time (ns)"]) / 1000
        rows.append(Kernel(name, op_type(name), _number(row["Instances"]), duration))
    return rows


NCU_METRICS = {"gpu__time_duration.sum", "dram__bytes_read.sum", "dram__bytes_write.sum"}
_TIME_US = {"nsecond": 0.001, "usecond": 1, "msecond": 1000, "second": 1e6}
_BYTES = {"byte": 1, "kbyte": 1000, "mbyte": 1e6, "gbyte": 1e9, "tbyte": 1e12}


def parse_ncu(output):
    """Join time and counters per invocation before aggregating each kernel."""
    rows = iter(_csv_rows(output, "ID"))
    first = next(rows, None)
    if first is None:
        return []
    from itertools import chain

    if "Metric Name" in first:
        records = (
            (row, row.get("Metric Name"), row.get("Metric Unit"), row.get("Metric Value"))
            for row in chain([first], rows)
        )
    else:
        # On the raw CSV page recent ncu releases place metrics in columns
        # and emit a separate units row above the invocations.
        metrics = NCU_METRICS.intersection(first)
        records = ((row, metric, first[metric], row.get(metric)) for row in rows for metric in metrics)
    invocations = defaultdict(dict)
    for row, metric, unit, value in records:
        if metric not in NCU_METRICS or value in (None, "", "n/a") or not row.get("Kernel Name"):
            continue
        scale = (_TIME_US if metric.startswith("gpu__") else _BYTES).get(unit.lower())
        if scale is None:
            raise ValueError(f"Unsupported ncu metric unit {unit}")
        invocations[(row.get("Process ID"), row["ID"], row["Kernel Name"])][metric] = _number(value) * scale
    return _aggregate([
        Kernel(name, op_type(name), 1, metrics["gpu__time_duration.sum"],
               sum(metrics[key] for key in NCU_METRICS if key.startswith("dram"))
               if NCU_METRICS <= metrics.keys() else None)
        for (_, _, name), metrics in invocations.items() if metrics.get("gpu__time_duration.sum", 0) > 0
    ])


def _aggregate(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[(row.name, row.op_type)].append(row)
    return [
        Kernel(name, op, sum(row.calls for row in group), sum(row.total_us for row in group),
               sum(row.dram_bytes for row in group) if all(row.dram_bytes is not None for row in group) else None)
        for (name, op), group in grouped.items()
    ]


def read_model_headers(model):
    """Read all shards of the exact admitted GGUF without reading its weights."""
    from .ccs.performance_baseline.model_layout import inspect_gguf

    model = Path(model)
    first = inspect_gguf(model)
    count = first["metadata"].get("split.count", 1)
    if count == 1:
        return [first]
    match = re.fullmatch(r"(.+)-00001-of-(\d{5})\.gguf", model.name)
    if not match or not 1 < count <= 64 or int(match[2]) != count:
        raise ValueError("Unsupported GGUF split inventory")
    headers = [first]
    for index in range(2, count + 1):
        header = inspect_gguf(model.with_name(f"{match[1]}-{index:05d}-of-{count:05d}.gguf"))
        if header["metadata"].get("split.no") != index - 1 or header["metadata"].get("split.count") != count:
            raise ValueError("Inconsistent GGUF split inventory")
        headers.append(header)
    return headers


def model_ops(headers, context_tokens, gpu_blocks, output_on_gpu, flash_attention):
    """Estimate bytes and FLOPs per incremental token from the GPU layer inventory."""
    meta = headers[0]["metadata"]
    arch = meta.get("general.architecture", "")
    def value(key, default=0):
        return meta.get(f"{arch}.{key}", default)
    experts, active = value("expert_count"), value("expert_used_count")
    layers = defaultdict(set)
    costs = defaultdict(lambda: [0., 0., 0.])

    def add(op, calls, size, flops):
        for index, value in enumerate((calls, size, flops)):
            costs[op][index] += value

    tied_output = not any(tensor["name"] == "output.weight"
                          for header in headers for tensor in header["tensors"])
    for header in headers:
        for tensor in header["tensors"]:
            name, shape = tensor["name"], tensor["gguf_shape"]
            match = re.match(r"blk\.(\d+)\.(.+)", name)
            if match:
                layer, name = int(match[1]), match[2]
                if gpu_blocks is not None and layer not in gpu_blocks:
                    continue
                layers[layer].add(name)
            elif not output_on_gpu or name != "output.weight" and not (tied_output and name == "token_embd.weight"):
                continue
            size = tensor.get("bytes", tensor.get("storage_extent_bytes", 0))
            count = math.prod(shape)
            if "ssm_conv" in name:
                add("SSM_CONV", 1, size + 8 * count, 2 * count)
            elif re.match(r"ssm_(?:a|dt|d)(?:\.|$)", name):
                add("SSM_SCAN", int(name.split(".")[0] == "ssm_a"), size + 8 * count, 6 * count)
            elif "_exps" in name and len(shape) >= 3 and experts and 0 < active <= experts:
                fraction = active / experts
                add("MUL_MAT_ID", 1, size * fraction, 2 * count * fraction)
            elif len(shape) == 2 and name.endswith("weight"):
                add("MUL_MAT", 1, size, 2 * count)
            elif "norm" in name and len(shape) == 1:
                add("RMS_NORM", 1, size + count * 8, 5 * count)

    width, heads = value("embedding_length"), value("attention.head_count")
    kv_heads = value("attention.head_count_kv", heads)
    if all(type(v) is int and v > 0 for v in (width, heads, kv_heads)):
        dim = value("attention.key_length", width // heads)
        attention_layers = sum(any("attn_q." in name or "attn_qkv." in name for name in names)
                               for names in layers.values())
        if attention_layers and type(dim) is int and dim > 0:
            add("FLASH_ATTN" if flash_attention else "ATTENTION", attention_layers,
                attention_layers * context_tokens * dim * kv_heads * 4,
                attention_layers * context_tokens * dim * heads * 4)
            if value("rope.dimension_count", dim):
                add("ROPE", attention_layers * 2, attention_layers * dim * (heads + kv_heads) * 8,
                    attention_layers * dim * (heads + kv_heads) * 6)
    return dict(costs)


def _decode(live):
    count = context = 0
    elapsed = 0.
    for row in live.get("completions", []):
        t = row.get("timings") or {}
        tokens = t.get("predicted_n", row.get("tokens_predicted"))
        ms = t.get("predicted_ms")
        rate = t.get("predicted_per_second")
        if type(tokens) is int and tokens >= 2:
            if _positive(rate):
                ms = 1000 * (tokens - 1) / rate
            if _positive(ms):
                elapsed += 1000 * ms
                context += (tokens - 1) * (int(t.get("prompt_n") or 0) + tokens // 2)
                count += tokens - 1
    if not count:
        raise ValueError("No live incremental decode timings")
    return count, elapsed, context // count


def _positive(value):
    return type(value) in (int, float) and math.isfinite(value) and value > 0


def _model_inventory(model, log, context):
    if model is None:
        return {}
    headers = read_model_headers(model)
    match = re.search(r"offloaded\s+(\d+)/(\d+)\s+layers to GPU", log)
    if match:
        offload, total = map(int, match.groups())
        meta = headers[0]["metadata"]
        count = meta.get(f"{meta.get('general.architecture')}.block_count", total - 1)
        output = offload == total or "offloading output layer to GPU" in log
        blocks = range(max(0, count - offload + int(output)), count)
        # Fully offloaded models include the output layer in the server count.
        if offload == total:
            blocks = None
    else:
        # Without an offload receipt, weight placement is unknown.
        return {}
    flash = bool(re.search(r"(?:flash_attn\s*=|flash attention(?: is)?)\s*(?:1\b|enabled|on\b)", log, re.I))
    return model_ops(headers, context, blocks, output, flash)


def event_capture(log, tokens):
    from .capability_capsules.cuda_op_timer.run import parse

    if "LLAMA_CUDA_OP_PROFILE " not in log:
        return None
    capture = parse(log, full=True)
    if capture["decode_steps"] != tokens:
        raise ValueError("CUDA event step count differs from observed incremental decode")
    return Capture("tier3a_cuda_events", [
        Kernel(row["op"], op_type(row["op"]), row["calls"], row["gpu_us"])
        for row in capture["operations"] if row["gpu_us"] > 0
    ], tokens, graph_active=False)


def target_scores(rows, bottleneck):
    """Use the five observed leaders and the decoded launch bottleneck."""
    scores = defaultdict(float)
    for row in sorted(rows, key=lambda r: -r["total_us"])[:5]:
        if (op := row["op_type"]) in TARGETS:
            scores[op] += row["pct_of_decode"] / 100
    if bottleneck == "launch_overhead":
        leader = max(scores.values(), default=0.)
        scores.update(LAUNCH=leader + 2., FUSE=leader + 1.)
    combined = defaultdict(float)
    for op, score in scores.items():
        combined[TARGETS[op]] += score
    return combined


def profile_decode(tier, live, *, target_profile, model=None, server_log="", telemetry=None, capture=None):
    tokens, decode_us, context = _decode(live)
    devices = capture.device_count if capture else 1
    bandwidth = hardware_spec(target_profile)["peak_bw_gbs"] * devices
    try:
        costs = _model_inventory(model, server_log, context)
    except (OSError, ValueError):
        if capture is None:
            raise
        costs = {}
    provenance = {"target_profile": target_profile, "requested_tier": tier,
                  "measured_tok_s": tokens * 1e6 / decode_us, "decode_tokens": tokens,
                  "telemetry": telemetry or {}, "cuda_device_count": devices,
                  "rm_profiling_admin_only": profiling_admin_only()}
    graph = re.search(r"graph(?:\s+|:\s*)nodes\s*=\s*(\d+)", server_log)
    if graph:
        provenance["graph_nodes"] = int(graph[1])
    reuse = re.findall(r"graphs reused\s*=\s*(\d+)", server_log)
    if reuse:
        provenance["max_server_graph_reuses_per_request"] = max(map(int, reuse))
    if capture is None:
        if not costs:
            raise ValueError("No CUDA events or verified GPU GGUF layer inventory")
        # Estimate time from per-op traffic, bounded by the measured decode window.
        # Unattributed time includes CPU, launch, cache and uncovered operators.
        weights = {op: max(size / (bandwidth * 1000), flops / 1e6) * tokens
                   for op, (_, size, flops) in costs.items()}
        ratio = min(1., decode_us / sum(weights.values()))
        capture = Capture("tier3a_cuda_events", [
            Kernel(op, op, calls * tokens, weights[op] * ratio)
            for op, (calls, _, _) in costs.items() if calls and weights[op] > 0
        ], tokens)
        provenance["timing_source"] = "gguf_model_calibrated_to_server_decode"
    else:
        provenance["timing_source"] = {"tier3a_cuda_events": "cuda_event_ops",
                                       "tier3a_nsys": "nsys_decode_trace",
                                       "tier3b_ncu": "nsys_decode_trace_with_ncu_dram_counters"}[capture.tier]

    provenance["capture_decode_tokens"] = capture.tokens
    kernels = sorted(_aggregate(capture.kernels), key=lambda k: (-k.total_us, k.name))
    timing_us = capture.decode_us or decode_us * capture.tokens / tokens
    per_op_us = defaultdict(float)
    for row in kernels:
        per_op_us[row.op_type] += row.total_us
    rows = []
    for row in kernels[:15]:
        size = row.dram_bytes
        if size is None and row.op_type in costs:
            size = costs[row.op_type][1] * capture.tokens * row.total_us / per_op_us[row.op_type]
        rows.append({"name": row.name, "op_type": row.op_type, "calls_per_tok": row.calls / capture.tokens,
                     "total_us": row.total_us, "pct_of_decode": 100 * row.total_us / timing_us,
                     "est_dram_bytes": size})
    measured_dram = bool(kernels) and all(k.dram_bytes is not None for k in kernels)
    dram = (sum(k.dram_bytes for k in kernels) / capture.tokens if measured_dram else
            sum(row[1] for row in costs.values()) if costs else None)
    provenance["dram_source"] = "ncu_counters" if measured_dram else "gguf_model" if costs else "unavailable"
    if capture.tier == "tier3b_ncu":
        provenance["per_kernel_dram_source"] = "ncu_samples_where_available_else_gguf"
        provenance["kernels_with_sampled_dram"] = sum(row.dram_bytes is not None for row in kernels)
    achieved = dram * provenance["measured_tok_s"] / 1e9 if dram is not None else None
    intensity = sum(row[2] for row in costs.values()) / dram if dram and costs else None
    launch = capture.launch_us / capture.tokens / 1000 if capture.launch_us is not None else None
    if launch is not None and launch * 1000 >= 0.15 * timing_us / capture.tokens:
        bottleneck = "launch_overhead"
    elif achieved is not None and achieved >= 0.60 * bandwidth:
        bottleneck = "memory_bw"
    elif intensity is not None and intensity >= 16 and achieved < 0.5 * bandwidth:
        bottleneck = "compute"
    else:
        bottleneck = "hybrid"
    ranked = sorted(target_scores(rows, bottleneck).items(), key=lambda item: (-item[1], item[0]))
    return load_profile(dict(
        schema=SCHEMA, profiler_tier=capture.tier, top_kernels=rows,
        launches_per_tok=capture.launches / capture.tokens if capture.launches is not None else None,
        cuda_graph_active=capture.graph_active, launch_overhead_ms=launch,
        dram_bytes_per_tok=dram, achieved_gbps=achieved, arithmetic_intensity=intensity,
        bottleneck_class=bottleneck, provenance=provenance,
        recommended_cc_targets=[{"cc_id": cc, "slot": slot} for (cc, slot), _ in ranked],
    ))


@lru_cache(maxsize=1)
def _validator():
    from jsonschema import Draft202012Validator

    path = Path(__file__).with_name("schemas") / "kernel-profile-1.schema.json"
    return Draft202012Validator(json.loads(path.read_text()))


def load_profile(profile=None, *, path=None):
    if profile is not None and path is not None:
        raise ValueError("Supply kernel_profile or kernel_profile_path")
    if path is not None:
        with Path(path).open("rb") as stream:
            data = stream.read(MAX_BYTES + 1)
        if len(data) > MAX_BYTES:
            raise ValueError("Kernel profile exceeds size limit")
        profile = json.loads(data)
    if profile is None:
        return None
    if not isinstance(profile, dict) or len(json.dumps(profile, allow_nan=False).encode()) > MAX_BYTES:
        raise ValueError("Invalid kernel profile size or type")
    if error := next(_validator().iter_errors(profile), None):
        raise ValueError(f"Invalid kernel profile at {error.json_path}: {error.message}")
    if any(left["total_us"] < right["total_us"]
           for left, right in zip(profile["top_kernels"], profile["top_kernels"][1:])):
        raise ValueError("Kernel rankings must be sorted by total time")
    return profile


def profile_artifact(store, task_id, source_artifacts, *, target=None):
    """Read a small profile from the same verified custody as its Lab report."""
    from .store import FactoryError

    for artifact_id in source_artifacts or ():
        if not isinstance(artifact_id, str) or not artifact_id.endswith(":" + FILENAME):
            continue
        try:
            entry = store._get("artifacts", task_id, artifact_id)
            if entry["size"] > MAX_BYTES:
                continue
            doc = load_profile(json.loads(store.artifact_bytes(task_id, artifact_id)))
            if not doc or target and doc.get("provenance", {}).get("target_profile") != target:
                continue
            return {"profile": doc, "artifact_id": artifact_id, "sha256": entry["sha256"]}
        except (FactoryError, OSError, ValueError, KeyError):
            continue
    return None


def _decode_nsys_summary(nsys, database, window):
    """Run the vendor CSV summary on a temporary export clipped to incremental decode."""
    from contextlib import closing
    import sqlite3
    import subprocess

    lo, hi = window["start_ns"], window["end_ns"]
    with closing(sqlite3.connect(database)) as db, db:
        db.execute("PRAGMA trusted_schema=OFF")
        db.execute("DELETE FROM CUPTI_ACTIVITY_KIND_KERNEL WHERE start >= ? OR end <= ?", (hi, lo))
        db.execute("UPDATE CUPTI_ACTIVITY_KIND_KERNEL SET start=max(start, ?), end=min(end, ?)", (lo, hi))
    result = subprocess.run([nsys, "stats", "--report", "cuda_gpu_kern_sum", "--format", "csv", str(database)],
                            capture_output=True, check=True, text=True, timeout=30)
    return parse_nsys(result.stdout)


def capture_native(tier, command, env, port, payload, *, workspace):
    """Run bounded diagnostics after the ordinary measurement has exited."""
    import sqlite3
    import subprocess
    from tempfile import TemporaryDirectory
    import time

    from . import kernel_trace

    payload = dict(payload, n_predict=min(payload["n_predict"], 33))
    if payload["n_predict"] < 2:
        return None, ""
    # An explicit host setting can point at a rootless installation outside PATH.
    def which(name):
        return shutil.which(os.environ.get(f"FACTORY_LAB_{name.upper()}") or name)

    tools = dict(profiler_tools(tier, which=which))
    failures = (OSError, ValueError, RuntimeError, KeyError, sqlite3.Error, subprocess.SubprocessError)
    def read_log(root):
        try:
            with (root / "server.log").open("rb") as stream:
                return stream.read(4 * 1024 * 1024).decode(errors="replace")
        except OSError:
            return ""

    command = [*command, "-lv", "4"]
    with TemporaryDirectory(dir=workspace, prefix=".kernel-capture-") as directory:
        root = Path(directory).resolve()
        if nsys := tools.get("nsys"):
            try:
                first, last, steps = kernel_trace.replay(
                    command, env, port, payload, root, profiler=True,
                    prefix=[nsys, "profile", "--sample=none", "--cpuctxsw=none", "--trace=cuda,nvtx",
                            "--cuda-graph-trace=node", "-o", str(root / "trace")],
                )
                report = root / "trace.nsys-rep"
                database = root / "trace.sqlite"
                if not 0 < report.stat().st_size <= 1 << 30:
                    raise ValueError("Invalid Nsight capture size")
                subprocess.run([nsys, "export", "--type=sqlite", "-o", str(database), str(report)],
                               timeout=60, check=True, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
                if database.stat().st_size > 1 << 30:
                    raise ValueError("Nsight export exceeds size limit")
                trace = kernel_trace.analyze(database, first, last, steps, deadline=time.monotonic() + 30)
                rows = [Kernel(row["name"], op_type(row["name"]), row["calls_per_tok"] * steps, row["total_us"])
                        for row in trace["top_kernels"]]
                try:
                    # The capture contains startup and prefill. Summarize only the
                    # same incremental decode window used for launch accounting.
                    summary = _decode_nsys_summary(nsys, database, trace["window"])
                    if (summary and sum(row.calls for row in rows) == sum(row.calls for row in summary)
                            and math.isclose(sum(row.total_us for row in rows),
                                             sum(row.total_us for row in summary), rel_tol=1e-6)):
                        rows = summary
                except failures:
                    pass
                count = trace["launches_per_tok"]
                launch = trace["launch_overhead_ms"]
                capture = Capture(
                    "tier3a_nsys", rows, steps,
                    count * steps if count is not None else None,
                    launch * steps * 1000 if launch is not None else None,
                    trace["cuda_graph"]["replay"] == "observed" if count is not None else None,
                    trace["decode_wall_ms_per_tok"] * steps * 1000, trace["device_count"],
                )
                log = read_log(root)
                if ncu := tools.get("ncu"):
                    capture = _sample_dram(
                        ncu, command, env, port, payload, root, capture, trace["kernels_before_decode"],
                    )
                return capture, log
            except failures:
                # The original GPU invocation and timing remain available.
                pass

        try:
            first, last, steps = kernel_trace.replay(
                command, dict(env, LLAMA_CUDA_OP_PROFILE="1"), port, payload, root,
            )
            log = read_log(root)
            events = event_capture(log, steps)
            if events:
                events.decode_us = (last[1] - first[1]) / 1000
            return events, log
        except failures:
            return None, read_log(root)


def _sample_dram(ncu, command, env, port, payload, root, trace, kernels_before_decode):
    """Sample bytes per invocation and weight them with the decode-scoped trace counts."""
    import subprocess

    from . import kernel_trace

    # Filter by observed decode symbols. The replay may collect a different
    # shape for a symbol, so all attributed DRAM counts remain estimates.
    selected = sorted(trace.kernels, key=lambda row: -row.total_us)[:15]
    names = [re.escape(row.name) for row in selected]
    csv_path = root / "ncu.csv"
    try:
        kernel_trace.replay(command, env, port, payload, root, prefix=[
            ncu, "--target-processes", "all", "--clock-control", "none", "--cache-control", "none",
            "--kernel-name-base", "demangled", "--kernel-name", "regex:^(" + "|".join(names) + ")$",
            "--graph-profiling", "node", "--rename-kernels", "off", "--launch-count", str(len(names) * 2),
            "--launch-skip-before-match", str(kernels_before_decode),
            "--metrics", ",".join(sorted(NCU_METRICS)), "--page", "raw", "--csv", "--log-file", str(csv_path),
        ])
        with csv_path.open("rb") as stream:
            raw = stream.read(16 * 1024 * 1024)
        samples = {row.name: row.dram_bytes / row.calls for row in parse_ncu(raw.decode(errors="replace"))
                   if row.dram_bytes is not None and row.calls > 0}
        if not samples:
            return trace
        trace.tier = "tier3b_ncu"
        trace.kernels = [
            Kernel(row.name, row.op_type, row.calls, row.total_us,
                   samples[row.name] * row.calls if row.name in samples else None)
            for row in trace.kernels
        ]
    except (OSError, ValueError, RuntimeError, KeyError, subprocess.SubprocessError):
        pass
    return trace
