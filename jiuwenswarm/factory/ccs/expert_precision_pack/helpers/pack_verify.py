"""Verify an expert precision pack against its stock source. Standard library only; reads headers and streams bytes.

Checks: the map covers every expert exactly once, bank sizes match the map, cold slabs equal the stock slabs, hot
slabs have the hot type (and equal the donor's, when one is given), the budget holds, every non-expert tensor is
byte-identical, and a disabled run is the stock pack byte for byte.
"""
import hashlib
from pathlib import Path
import struct

from gguf_header import read_header, tensor_nbytes
from pack_plan import COLD, EXPERT_TENSOR, HOT, MAP_TENSOR, bank_tensor_name, expert_tensors, sha256_file, slab_bytes


def shard_paths(first):
    first = Path(first)
    stem = first.name
    marker = stem.rfind("-of-")
    if marker < 0:
        return [first]
    prefix, count = stem[:marker - 5], int(stem[marker + 4:marker + 9])
    return [first.with_name(f"{prefix}{i:05d}-of-{count:05d}.gguf") for i in range(1, count + 1)]


def load(paths):
    rows, metadata = {}, {}
    for path in paths:
        header = read_header(path, keep_arrays="expert_precision.")
        metadata.update(header["metadata"])
        for tensor in header["tensors"]:
            if tensor["name"] in rows:
                raise ValueError(f"duplicate tensor {tensor['name']}")
            rows[tensor["name"]] = dict(tensor, file=str(path), start=header["data_start"] + tensor["offset"],
                                        nbytes=tensor_nbytes(tensor))
    return rows, metadata


def read_range(tensor, first=0, size=None):
    size = tensor["nbytes"] - first if size is None else size
    with open(tensor["file"], "rb") as handle:
        handle.seek(tensor["start"] + first)
        return handle.read(size)


def digest(tensor, first=0, size=None, chunk=1 << 22):
    size = tensor["nbytes"] - first if size is None else size
    h = hashlib.sha256()
    with open(tensor["file"], "rb") as handle:
        handle.seek(tensor["start"] + first)
        while size > 0:
            block = handle.read(min(chunk, size))
            if not block:
                raise ValueError("tensor data is truncated")
            h.update(block)
            size -= len(block)
    return h.hexdigest()


def verify_pack(source_first, pack_first, budget_extra_bytes=None, expect_disabled=False, donor_first=None):
    checks = []

    def record(name, ok, detail):
        checks.append({"name": name, "status": "pass" if ok else "fail", "detail": detail})

    src_paths, pack_paths = shard_paths(source_first), shard_paths(pack_first)
    src, _ = load(src_paths)
    pack, meta = load(pack_paths)
    banked = meta.get("expert_precision.banked_layers")
    stats = {"banked_layers": 0, "hot_experts": 0, "cold_experts": 0}

    if expect_disabled or "expert_precision.version" not in meta:
        same = [sha256_file(a) == sha256_file(b) for a, b in zip(src_paths, pack_paths)] if len(src_paths) == len(pack_paths) else [False]
        stock_meta = not any(key.startswith("expert_precision.") for key in meta)
        record("stock_fallback", all(same) and stock_meta,
               f"byte-identical stock shards={all(same)}, stock-format metadata={stock_meta}")
        return {"done": all(c["status"] == "pass" for c in checks), "checks": checks, "stats": stats}

    groups = expert_tensors(list(src.values()))
    zeros = meta.get("expert_precision.zero_slots")
    hot_type = meta.get("expert_precision.hot_type")
    format_ok = (meta.get("expert_precision.version") == 1 and type(zeros) is int and zeros > 0
                 and isinstance(hot_type, str) and bool(hot_type) and isinstance(banked, list) and bool(banked)
                 and all(type(layer) is int and layer in groups for layer in banked)
                 and len(set(banked)) == len(banked))
    record("pack_format", format_ok,
           f"version={meta.get('expert_precision.version')}, zero_slots={zeros!r}, hot_type={hot_type!r}, "
           f"banked_layers={banked!r} (distinct source expert layers required)")
    if not format_ok:
        return {"done": False, "checks": checks, "stats": stats}
    donor = load(shard_paths(donor_first))[0] if donor_first else None

    map_problems, size_problems, cold_problems, hot_problems = [], [], [], []
    consumed = set()
    for layer in banked:
        map_name = MAP_TENSOR.format(layer=layer)
        mt = pack.get(map_name)
        if mt is None or mt["type"] != "i32" or len(mt["shape"]) != 2 or mt["shape"][0] != 2:
            map_problems.append(f"layer {layer}: map tensor missing or not i32 [2, n_expert]")
            continue
        consumed.add(map_name)
        n_expert = mt["shape"][1]
        raw = read_range(mt)
        rows = [struct.unpack_from("<2i", raw, 8 * e) for e in range(n_expert)]
        members = {COLD: [], HOT: []}
        for expert, (bank, slot) in enumerate(rows):
            if bank not in (COLD, HOT):
                map_problems.append(f"layer {layer}: expert {expert} names bank {bank}")
                continue
            members[bank].append((slot, expert))
        for bank in (COLD, HOT):
            slots = sorted(s for s, _ in members[bank])
            if slots != list(range(len(slots))):
                map_problems.append(f"layer {layer}: bank {bank} slots are not 0..{len(slots) - 1} once each")
        if any(n_expert != g["shape"][-1] for g in groups.get(layer, [])):
            map_problems.append(f"layer {layer}: map covers {n_expert} experts, stock has a different count")
        stats["banked_layers"] += 1
        stats["hot_experts"] += len(members[HOT])
        stats["cold_experts"] += len(members[COLD])
        for tensor in groups.get(layer, []):
            consumed.add(tensor["name"])
            weight = EXPERT_TENSOR.match(tensor["name"])[3] == "weight"
            for bank in (HOT, COLD):
                bank_name = bank_tensor_name(tensor["name"], bank)
                expected = len(members[bank])
                bt = pack.get(bank_name)
                if expected == 0:
                    if bt is not None:
                        size_problems.append(f"{bank_name}: present but the map gives it no experts")
                    continue
                if bt is None:
                    size_problems.append(f"{bank_name}: missing, the map gives it {expected} experts")
                    continue
                consumed.add(bank_name)
                if bt["shape"][-1] != expected + zeros or bt["shape"][:-1] != tensor["shape"][:-1]:
                    size_problems.append(f"{bank_name}: shape {bt['shape']} but the map gives {expected} experts and {zeros} zero slots")
                    continue
                tail = slab_bytes(bt) * zeros
                if tail and any(read_range(bt, bt["nbytes"] - tail, tail)):
                    size_problems.append(f"{bank_name}: the {zeros} trailing zero slots are not all zero")
                order = [e for _, e in sorted(members[bank])]
                if bank == COLD or not weight:
                    if bt["type"] != tensor["type"]:
                        cold_problems.append(f"{bank_name}: type {bt['type']} differs from stock {tensor['type']}")
                        continue
                    slab = slab_bytes(tensor)
                    for slot, expert in enumerate(order):
                        if digest(bt, slot * slab, slab) != digest(tensor, expert * slab, slab):
                            cold_problems.append(f"{bank_name}: slot {slot} differs from stock expert {expert}")
                            break
                else:
                    if bt["type"] != hot_type:
                        hot_problems.append(f"{bank_name}: type {bt['type']} but hot_type is {hot_type}")
                    elif donor is not None:
                        dt = donor.get(tensor["name"])
                        if dt is None or dt["type"] != hot_type:
                            hot_problems.append(f"{bank_name}: donor has no {hot_type} tensor of that name")
                        else:
                            slab = bt["nbytes"] // (expected + zeros)
                            for slot, expert in enumerate(order):
                                if digest(bt, slot * slab, slab) != digest(dt, expert * slab, slab):
                                    hot_problems.append(f"{bank_name}: slot {slot} differs from donor expert {expert}")
                                    break
    record("map_covers_every_expert_once", not map_problems, map_problems or f"{stats['banked_layers']} layers")
    record("bank_sizes_match_map", not size_problems, size_problems or "every bank has the map's expert count")
    record("cold_bank_matches_stock", not cold_problems, cold_problems or "cold slabs equal stock slabs")
    record("hot_bank_type_and_source", not hot_problems, hot_problems or f"hot bank is {hot_type}")

    # Every other tensor of the pack, banked layers excluded, must be the stock tensor byte for byte.
    other_problems = []
    banked_set = set(banked)
    for name, tensor in src.items():
        match = EXPERT_TENSOR.match(name)
        if match and int(match[1]) in banked_set:
            continue
        mine = pack.get(name)
        if mine is None:
            other_problems.append(f"{name}: missing from the pack")
        elif (mine["shape"], mine["type"]) != (tensor["shape"], tensor["type"]) or digest(mine) != digest(tensor):
            other_problems.append(f"{name}: differs from stock")
        consumed.add(name)
    extra = sorted(set(pack) - consumed)
    other_problems += [f"{name}: unexpected tensor" for name in extra]
    record("non_expert_identical", not other_problems, other_problems or "all other tensors are byte-identical")

    if budget_extra_bytes is not None:
        stock_expert = sum(t["nbytes"] for n, t in src.items() if EXPERT_TENSOR.match(n) and int(EXPERT_TENSOR.match(n)[1]) in banked_set)
        pack_expert = sum(t["nbytes"] for n, t in pack.items()
                          if "_exps_hot." in n or "_exps_cold." in n or n.endswith(".expert_bank_map.weight"))
        extra_bytes = pack_expert - stock_expert
        record("budget_respected", extra_bytes <= budget_extra_bytes,
               f"extra {extra_bytes} bytes against a budget of {budget_extra_bytes}")
        stats["extra_bytes"] = extra_bytes
    return {"done": all(c["status"] == "pass" for c in checks), "checks": checks, "stats": stats}
