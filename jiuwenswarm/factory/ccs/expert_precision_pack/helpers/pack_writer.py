"""Write an expert precision pack with gguf-py: a hot bank, a cold bank and a per-layer expert map.

Needs numpy and gguf-py (`gguf/` in the llama.cpp source tree). The source is read through the header offsets,
tensor by tensor, so peak memory is one expert tensor, never the model. This module writes no engine code and
quantizes nothing itself: cold slabs are byte copies of the stock pack, hot slabs are byte copies of a donor pack
of the hot type, or come out of the stock `llama-quantize` run on a high-precision source (`hot_from_quantizer`).
"""
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys

if os.environ.get("GGUF_PY"):  # a llama.cpp checkout's gguf-py, when gguf is not installed
    sys.path.insert(0, os.environ["GGUF_PY"])

import numpy as np  # noqa: E402

import gguf  # noqa: E402
from gguf_header import GGML_TYPES, TYPE_ID, read_header, tensor_nbytes  # noqa: E402
from pack_plan import (BANK_FORMAT_VERSION, COLD, EXPERT_TENSOR, HOT, MAP_TENSOR, bank_tensor_name, build_map,
                       expert_tensors, sha256_file, slab_bytes)

COPY_SKIP_PREFIXES = ("GGUF.", "split.")


def shard_paths(first):
    """All shards of a split GGUF given any of them, or the single file."""
    first = Path(first)
    stem = first.name
    marker = stem.rfind("-of-")
    if marker < 0:
        return [first]
    prefix = stem[:marker - 5]
    count = int(stem[marker + 4:marker + 9])
    paths = [first.with_name(f"{prefix}{i:05d}-of-{count:05d}.gguf") for i in range(1, count + 1)]
    missing = [p.name for p in paths if not p.is_file()]
    if missing:
        raise FileNotFoundError(f"missing shards: {missing}")
    return paths


class Source:
    """The tensors of a (possibly split) GGUF: header rows with the absolute file offset of their data."""

    def __init__(self, first):
        self.paths = shard_paths(first)
        self.headers = [read_header(p) for p in self.paths]
        self.tensors = []
        for path, header in zip(self.paths, self.headers):
            for tensor in header["tensors"]:
                row = dict(tensor, file=str(path), start=header["data_start"] + tensor["offset"],
                           nbytes=tensor_nbytes(tensor))
                self.tensors.append(row)
        self.by_name = {t["name"]: t for t in self.tensors}

    def read(self, tensor, first=0, count=None, last_dim=None):
        """Bytes of a tensor, or of `count` slabs starting at slab `first` along the last (expert) axis."""
        if count is None:
            return np.memmap(tensor["file"], dtype=np.uint8, mode="r", offset=tensor["start"], shape=(tensor["nbytes"],))
        slab = slab_bytes(tensor)
        return np.memmap(tensor["file"], dtype=np.uint8, mode="r", offset=tensor["start"] + first * slab,
                         shape=(count * slab,))


def byte_shape(shape, type_name, n_last):
    """numpy-order byte shape of a quantized tensor whose last ggml dim is n_last."""
    _, block, size = GGML_TYPES[TYPE_ID[type_name]]
    return tuple(reversed([shape[0] // block * size] + list(shape[1:-1]) + [n_last]))


def raw_type(type_name):
    return gguf.GGMLQuantizationType(TYPE_ID[type_name])


def copy_kv(writer, source):
    reader = gguf.GGUFReader(source.paths[0])
    for field in reader.fields.values():
        if field.name.startswith(COPY_SKIP_PREFIXES) or field.name in ("general.architecture",):
            continue
        vtype = field.types[0]
        sub = field.types[-1] if vtype == gguf.GGUFValueType.ARRAY else None
        writer.add_key_value(field.name, field.contents(), vtype, sub_type=sub)
    return reader


def stock_copy(source, out_dir):
    """The disabled path: the stock pack, byte for byte, under its own file names."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    files = []
    for path in source.paths:
        target = out_dir / path.name
        shutil.copyfile(path, target)
        files.append(str(target))
    return files


def quantize_hot(source, plan, hot_type, hot_source, quantizer, work_dir):
    """Build the hot experts with the stock llama-quantize.

    Writes an intermediate GGUF holding only the hot experts of every banked expert weight tensor at the type of
    `hot_source`, runs `quantizer --tensor-type ffn_.*_exps.weight=<hot_type>` over it and returns the quantized
    Source and the command. This path needs a real llama-quantize; the tests drive it with a stand-in.
    """
    work_dir = Path(work_dir)
    work_dir.mkdir(parents=True, exist_ok=True)
    hp = Source(hot_source)
    intermediate = work_dir / "hot-intermediate.gguf"
    arch = str(gguf.GGUFReader(source.paths[0]).get_field("general.architecture").contents())
    writer = gguf.GGUFWriter(str(intermediate), arch=arch)
    copy_kv(writer, source)
    jobs = []
    for layer, experts in sorted((int(k), v) for k, v in plan["hot"].items()):
        for tensor in expert_tensors(hp.tensors)[layer]:
            if EXPERT_TENSOR.match(tensor["name"])[3] == "weight":
                jobs.append((tensor, experts))
                shape = tensor["shape"][:-1] + [len(experts)]
                add_info(writer, tensor["name"], shape, tensor["type"], nbytes_of(tensor["type"], shape))
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_ti_data_to_file()
    for tensor, experts in jobs:
        writer.write_tensor_data(as_array(gather(hp, tensor, experts), tensor["type"]))
    writer.close()
    out = work_dir / "hot-quantized.gguf"
    prefix = [str(q) for q in quantizer] if isinstance(quantizer, list) else [str(quantizer)]
    command = [*prefix, "--tensor-type", f"ffn_.*_exps.weight={hot_type}", str(intermediate), str(out), "Q8_0"]
    subprocess.run(command, check=True, capture_output=True)
    return Source(out), command


def write_pack(source, out_dir, plan, hot_type, hot_donor=None, hot_quantized=None, max_shard_bytes=0,
               name="pack", extra_kv=None, zero_slots=0):
    """Write the banked pack. `plan["hot"]` maps layer -> hot expert ids. Returns the list of files written."""
    out_dir = Path(out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    groups = expert_tensors(source.tensors)
    hot_layers = {int(k): v for k, v in plan["hot"].items()}
    arch = str(gguf.GGUFReader(source.paths[0]).get_field("general.architecture").contents())
    writer = gguf.GGUFWriter(str(out_dir / f"{name}.gguf"), arch=arch, split_max_size=max_shard_bytes)
    copy_kv(writer, source)
    writer.add_uint32("expert_precision.version", BANK_FORMAT_VERSION)
    writer.add_string("expert_precision.hot_type", hot_type)
    writer.add_uint32("expert_precision.zero_slots", zero_slots)
    writer.add_array("expert_precision.banked_layers", sorted(hot_layers))
    writer.add_array("expert_precision.hot_count", [len(hot_layers[k]) for k in sorted(hot_layers)])
    for key, value in (extra_kv or {}).items():
        writer.add_string(key, str(value))

    emit = []  # (kind, payload) in write order; the same list drives the tensor infos and the data pass
    for tensor in source.tensors:
        match = EXPERT_TENSOR.match(tensor["name"])
        layer = int(match[1]) if match else None
        if layer not in hot_layers:
            emit.append(("copy", tensor, None))
            continue
        n_expert = tensor["shape"][-1]
        rows, counts = build_map(n_expert, hot_layers[layer])
        for bank in (HOT, COLD):
            if counts[bank] == 0:
                continue
            members = [e for e in range(n_expert) if rows[e][0] == bank]
            emit.append(("bank", tensor, (bank, members)))
        if match[2] == "ffn_down_exps" and match[3] == "weight":
            emit.append(("map", layer, rows))
    for layer in hot_layers:
        if not any(kind == "map" and item == layer for kind, item, _ in emit):
            n_expert = groups[layer][0]["shape"][-1]
            emit.append(("map", layer, build_map(n_expert, hot_layers[layer])[0]))

    def bank_type(tensor, bank):
        weight = EXPERT_TENSOR.match(tensor["name"])[3] == "weight"
        return hot_type if bank == HOT and weight else tensor["type"]

    for kind, item, payload in emit:
        if kind == "copy":
            add_info(writer, item["name"], item["shape"], item["type"], item["nbytes"])
        elif kind == "bank":
            bank, members = payload
            ttype = bank_type(item, bank)
            shape = item["shape"][:-1] + [len(members) + zero_slots]
            nbytes = nbytes_of(ttype, shape)
            add_info(writer, bank_tensor_name(item["name"], bank), shape, ttype, nbytes)
        else:
            writer.add_tensor_info(MAP_TENSOR.format(layer=item), (len(payload), 2), np.int32, len(payload) * 8)
    writer.write_header_to_file()
    writer.write_kv_data_to_file()
    writer.write_ti_data_to_file()

    for kind, item, payload in emit:
        if kind == "copy":
            writer.write_tensor_data(as_array(source.read(item), item["type"]))
        elif kind == "bank":
            bank, members = payload
            weight = EXPERT_TENSOR.match(item["name"])[3] == "weight"
            if bank == HOT and weight:
                data = hot_bytes(item, members, hot_type, hot_donor, hot_quantized, hot_layers, source)
            else:
                data = gather(source, item, members)
            if zero_slots:
                data = np.concatenate([np.asarray(data), np.zeros(zero_slots * nbytes_of(bank_type(item, bank), item["shape"][:-1] + [1]), dtype=np.uint8)])
            writer.write_tensor_data(as_array(data, bank_type(item, bank)))
        else:
            writer.write_tensor_data(np.asarray(payload, dtype=np.int32).reshape(len(payload), 2))
    writer.close()
    return sorted(str(p) for p in out_dir.glob(f"{name}*.gguf"))


def nbytes_of(type_name, shape):
    from gguf_header import type_nbytes
    n = 1
    for dim in shape:
        n *= dim
    return type_nbytes(type_name, n)


def add_info(writer, name, shape, type_name, nbytes):
    if type_name in ("f32", "f16", "i32", "i64", "i16", "i8", "f64"):
        dtype = {"f32": np.float32, "f16": np.float16, "i32": np.int32, "i64": np.int64, "i16": np.int16,
                 "i8": np.int8, "f64": np.float64}[type_name]
        writer.add_tensor_info(name, tuple(reversed(shape)), dtype, nbytes)
    else:
        _, block, size = GGML_TYPES[TYPE_ID[type_name]]
        writer.add_tensor_info(name, tuple(reversed([shape[0] // block * size] + list(shape[1:]))), np.uint8, nbytes,
                               raw_dtype=raw_type(type_name))


def as_array(data, type_name):
    if type_name in ("f32", "f16", "i32", "i64", "i16", "i8", "f64"):
        dtype = {"f32": np.float32, "f16": np.float16, "i32": np.int32, "i64": np.int64, "i16": np.int16,
                 "i8": np.int8, "f64": np.float64}[type_name]
        return np.asarray(data).view(dtype)
    return np.asarray(data)


def gather(source, tensor, members):
    """The slabs of `members` (ascending expert ids), runs of consecutive experts read in one piece."""
    runs, start = [], None
    for index, expert in enumerate(members):
        if start is None:
            start, previous = expert, expert
        elif expert == previous + 1:
            previous = expert
        else:
            runs.append((start, previous - start + 1))
            start, previous = expert, expert
    if start is not None:
        runs.append((start, previous - start + 1))
    return np.concatenate([source.read(tensor, first, count) for first, count in runs])


def hot_bytes(tensor, members, hot_type, donor, quantized, hot_layers, source):
    layer = int(EXPERT_TENSOR.match(tensor["name"])[1])
    if quantized is not None:
        q = quantized.by_name[tensor["name"]]
        if q["type"] != hot_type:
            raise ValueError(f"{tensor['name']}: quantizer wrote {q['type']}, wanted {hot_type}")
        return quantized.read(q)
    if donor is None:
        raise ValueError("hot experts need a donor pack of the hot type or a quantizer run")
    d = donor.by_name[tensor["name"]]
    if d["type"] != hot_type or d["shape"] != tensor["shape"]:
        raise ValueError(f"{tensor['name']}: donor is {d['type']} {d['shape']}, wanted {hot_type} {tensor['shape']}")
    return gather(donor, d, members)
