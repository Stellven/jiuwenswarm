"""Plan which experts of each MoE layer go to the hot bank, inside an extra-byte budget.

Standard library only. The planner is a pure function of the per-expert routing counts, the tensor shapes and
types of the stock pack, the hot type and the budget, so a reviewer can recompute it. Bank slots follow ascending
expert id inside each bank.
"""
import hashlib
import json
from pathlib import Path
import re
import struct

from gguf_header import GGML_TYPES, TYPE_ID, tensor_nbytes, type_nbytes

EXPERT_TENSOR = re.compile(r"^blk\.(\d+)\.(ffn_(?:up|gate|down|gate_up)_exps)\.(weight|scale|input_scale|bias)$")
MAP_TENSOR = "blk.{layer}.expert_bank_map.weight"
BANK_FORMAT_VERSION = 1
COLD, HOT = 0, 1


def sha256_file(path, chunk=1 << 22):
    digest = hashlib.sha256()
    with open(path, "rb") as handle:
        while block := handle.read(chunk):
            digest.update(block)
    return digest.hexdigest()


def bank_tensor_name(name, bank):
    """`blk.3.ffn_up_exps.weight` -> `blk.3.ffn_up_exps_hot.weight`."""
    match = EXPERT_TENSOR.match(name)
    if not match:
        raise ValueError(f"not an expert tensor: {name}")
    layer, base, kind = match.groups()
    return f"blk.{layer}.{base}_{'hot' if bank == HOT else 'cold'}.{kind}"


def expert_tensors(tensors):
    """Group the expert tensors of a pack by layer: {layer: [tensor, ...]}. The last ggml dim is the expert axis."""
    layers = {}
    for tensor in tensors:
        match = EXPERT_TENSOR.match(tensor["name"])
        if match:
            layers.setdefault(int(match[1]), []).append(tensor)
    return layers


def slab_bytes(tensor):
    """Bytes of one expert slab of a tensor whose last ggml dim is the expert axis."""
    n = 1
    for dim in tensor["shape"][:-1]:
        n *= dim
    return type_nbytes(tensor["type"], n)


def load_profile(path, n_layer=None, n_expert=None):
    """Routing counts per layer: JSON {"layers": [{"layer": n, "counts": [...]}]} or raw little-endian uint32 rows."""
    path = Path(path)
    if path.suffix == ".json":
        rows = {int(item["layer"]): [float(c) for c in item["counts"]] for item in json.loads(path.read_text())["layers"]}
    else:
        if not n_layer or not n_expert:
            raise ValueError("a binary profile needs n_layer and n_expert")
        data = path.read_bytes()
        row = n_expert * 4
        if len(data) % row or not n_layer <= len(data) // row <= n_layer + 8:
            raise ValueError("binary profile shape differs from the model dimensions")
        rows = {i: list(map(float, struct.unpack_from(f"<{n_expert}I", data, i * row))) for i in range(n_layer)}
    for layer, counts in rows.items():
        if any(c < 0 or c != c or c == float("inf") for c in counts):
            raise ValueError(f"layer {layer}: counts must be finite and nonnegative")
    return rows


def layer_costs(group, hot_type):
    """(n_expert, cold_bytes_per_expert, hot_bytes_per_expert, eligible) of one layer's expert tensors.

    Only `weight` tensors change type; scale and bias tensors are split with their own type, so they cost the same
    in both banks. A layer is ineligible when the hot type cannot hold a row of one of its weight tensors.
    """
    n_expert = {t["shape"][-1] for t in group}
    if len(n_expert) != 1:
        raise ValueError("expert tensors of a layer disagree on the expert count")
    cold = hot = 0
    eligible = True
    _, block, _ = GGML_TYPES[TYPE_ID[hot_type]]
    for tensor in group:
        size = slab_bytes(tensor)
        cold += size
        if EXPERT_TENSOR.match(tensor["name"])[3] == "weight":
            if tensor["shape"][0] % block:
                eligible = False
                hot += size
            else:
                hot += type_nbytes(hot_type, tensor["shape"][0] * _rest(tensor))
        else:
            hot += size
    return n_expert.pop(), cold, hot, eligible


def _rest(tensor):
    n = 1
    for dim in tensor["shape"][1:-1]:
        n *= dim
    return n


def map_bytes(n_expert):
    return n_expert * 2 * 4


def plan_pack(layer_info, counts, extra_budget_bytes, max_hot_per_layer=None, layer_weights=None, min_count=0.0,
              zero_slots=0, min_hot_per_layer=1):
    """Greedy global plan, repeated without the layers that end below `min_hot_per_layer` hot experts.

    A banked layer pays for its map and zero slots whatever it gains, so a layer with a handful of hot experts is
    left stock. See `_plan_once` for the greedy rule.
    """
    excluded = set()
    while True:
        plan = _plan_once({k: v for k, v in layer_info.items() if k not in excluded}, counts, extra_budget_bytes,
                          max_hot_per_layer, layer_weights, min_count, zero_slots)
        small = {int(k) for k, v in plan["hot"].items() if len(v) < min_hot_per_layer}
        if not small:
            return plan
        excluded |= small


def _plan_once(layer_info, counts, extra_budget_bytes, max_hot_per_layer, layer_weights, min_count, zero_slots):
    """Greedy global plan.

    layer_info: {layer: (n_expert, cold_bytes, hot_bytes, eligible)}; counts: {layer: [count per expert]}.
    Score is count times the layer weight (default 1). Experts are taken by score, ties by (layer, expert), while
    the extra bytes (hot minus cold, plus on the first hot expert of a layer its map and its zero slots, `zero_slots`
    all-zero expert slabs at the end of each bank) fit the budget. An expert with a score of zero (or at most
    min_count) is never promoted.
    """
    layer_weights = layer_weights or {}
    candidates = []
    for layer, (n_expert, _, _, eligible) in layer_info.items():
        if not eligible:
            continue
        row = counts.get(layer)
        if row is None or len(row) != n_expert:
            raise ValueError(f"layer {layer}: profile has {None if row is None else len(row)} experts, pack has {n_expert}")
        weight = layer_weights.get(layer, 1.0)
        candidates += [(-(row[e] * weight), layer, e) for e in range(n_expert) if row[e] * weight > min_count]
    candidates.sort()
    hot, used, per_layer = {}, 0, {}
    for _, layer, expert in candidates:
        n_expert, cold, hotb, _ = layer_info[layer]
        if max_hot_per_layer is not None and per_layer.get(layer, 0) >= max_hot_per_layer:
            continue
        first = layer not in per_layer
        cost = hotb - cold + (map_bytes(n_expert) + zero_slots * (cold + hotb) if first else 0)
        if used + cost > extra_budget_bytes:
            continue
        used += cost
        per_layer[layer] = per_layer.get(layer, 0) + 1
        hot.setdefault(layer, []).append(expert)
    for experts in hot.values():
        experts.sort()
    return {"hot": {str(k): v for k, v in sorted(hot.items())}, "extra_bytes": used,
            "budget_extra_bytes": extra_budget_bytes, "zero_slots": zero_slots, "banked_layers": len(hot),
            "hot_experts": sum(map(len, hot.values()))}


def build_map(n_expert, hot_experts):
    """Per-expert (bank, slot) rows; slots ascend with the expert id inside each bank."""
    hot, rows, nxt = set(hot_experts), [], [0, 0]
    for expert in range(n_expert):
        bank = HOT if expert in hot else COLD
        rows.append((bank, nxt[bank]))
        nxt[bank] += 1
    return rows, nxt


def plan_from_headers(headers, profile, hot_type, extra_budget_bytes, **options):
    """Plan from the header dicts of the source shards (see gguf_header.read_header)."""
    tensors = [t for h in headers for t in h["tensors"]]
    groups = expert_tensors(tensors)
    if not groups:
        raise ValueError("the source has no expert tensors")
    info = {layer: layer_costs(group, hot_type) for layer, group in groups.items()}
    return plan_pack(info, profile, extra_budget_bytes, **options), info
