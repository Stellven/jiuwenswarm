"""Read a GGUF tensor directory and validate the byte ranges a checkpoint reader indexes."""
import argparse
from io import BytesIO
import json
import os
from pathlib import Path
import struct

# (bytes per block, elements per block) for the formats a Spark checkpoint uses.
TYPES = {0: (4, 1), 1: (2, 1), 2: (18, 32), 8: (34, 32), 12: (144, 256), 14: (210, 256),
         16: (66, 256), 26: (4, 1), 30: (2, 1), 39: (17, 32)}
SCALARS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}


class Reader:
    def __init__(self, stream, file_size):
        self.stream, self.file_size = stream, file_size

    def exact(self, size):
        if size > self.file_size - self.stream.tell():
            raise ValueError("truncated GGUF directory")
        data = self.stream.read(size)
        if len(data) != size:
            raise ValueError("truncated GGUF directory")
        return data

    def take(self, fmt):
        fmt = "<" + fmt
        return struct.unpack(fmt, self.exact(struct.calcsize(fmt)))[0]

    def string(self):
        return self.exact(self.take("Q")).decode("utf-8")

    def value(self, kind):
        if kind == 8:
            return self.string()
        if kind == 9:
            inner, count = self.take("I"), self.take("Q")
            return [self.value(inner) for _ in range(count)]
        return self.take(SCALARS[kind])


def read_directory(data, file_size=None):
    """Parse the header and tensor infos of a GGUF v2 or v3 buffer."""
    stream = BytesIO(data) if isinstance(data, bytes) else data
    if file_size is None:
        file_size = len(data) if isinstance(data, bytes) else os.fstat(stream.fileno()).st_size
    reader = Reader(stream, file_size)
    if reader.exact(4) != b"GGUF":
        raise ValueError("not a GGUF file")
    version, n_tensors, n_kv = reader.take("I"), reader.take("Q"), reader.take("Q")
    if version not in (2, 3):
        raise ValueError(f"unsupported GGUF version {version}")
    alignment = 32
    for _ in range(n_kv):
        key, kind = reader.string(), reader.take("I")
        value = reader.value(kind)
        if key == "general.alignment":
            if kind != 4 or not value or value & (value - 1):
                raise ValueError("invalid GGUF alignment")
            alignment = value
    tensors = []
    for _ in range(n_tensors):
        name = reader.string()
        dims = [reader.take("Q") for _ in range(reader.take("I"))]
        tensors.append({"name": name, "dims": dims, "type": reader.take("I"), "offset": reader.take("Q")})
    # On disk GGUF stores tensors consecutively at padded offsets. Logical aliases
    # can still be tested by feeding a loader directory directly to validate().
    next_offset = 0
    for tensor in tensors:
        size = nbytes(tensor)
        if size is None:
            raise ValueError(f"cannot size {tensor['name']} with GGUF type {tensor['type']} and shape {tensor['dims']}")
        if tensor["offset"] != next_offset:
            raise ValueError(f"{tensor['name']} offset {tensor['offset']} does not match padded end {next_offset}")
        next_offset += -(-size // alignment) * alignment
    data_offset = -(-stream.tell() // alignment) * alignment
    return {"version": version, "alignment": alignment, "data_offset": data_offset, "tensors": tensors,
            "file_size": file_size}


def nbytes(tensor):
    """Byte size of a tensor, or None for a type this helper does not know."""
    if tensor["type"] not in TYPES:
        return None
    block, per_block = TYPES[tensor["type"]]
    elements = 1
    for dim in tensor["dims"]:
        elements *= dim
    if not tensor["dims"] or tensor["dims"][0] % per_block:
        return None
    return elements // per_block * block


def validate(directory):
    """Return stats and problems. Hard problems must stop the load; soft ones are only counted."""
    hard, soft, ranges, names = [], [], [], set()
    experts = 0
    for tensor in directory["tensors"]:
        name, size = tensor["name"], nbytes(tensor)
        if name in names:
            hard.append(f"duplicate tensor name {name}")
        names.add(name)
        if size is None:
            soft.append(f"unknown size for {name} (type {tensor['type']})")
            continue
        start = directory["data_offset"] + tensor["offset"]
        if tensor["offset"] % directory["alignment"]:
            hard.append(f"{name} offset {tensor['offset']} is not {directory['alignment']} byte aligned")
        if start + size > directory["file_size"]:
            hard.append(f"{name} data is not within the file bounds")
        if size == 0:
            soft.append(f"{name} has zero length")
        ranges.append((start, start + size, name))
        if "_exps." in name and len(tensor["dims"]) == 3:
            experts += 1
    ranges.sort()
    for (a0, a1, an), (b0, b1, bn) in zip(ranges, ranges[1:]):
        if (a0, a1) == (b0, b1):
            soft.append(f"{an} and {bn} alias one range")
        elif b0 < a1:
            hard.append(f"{an} and {bn} overlap")
    sized = [r for r in ranges if r[1] > r[0]]
    stats = {"tensors": len(directory["tensors"]), "bytes_indexed": sum(r[1] - r[0] for r in sized),
             "expert_tensors": experts, "rejected": len(soft)}
    return {"stats": stats, "hard": hard, "soft": soft}


def expert_range(directory, name, expert):
    """Byte range of one expert slice of a 3D `_exps` tensor: offset plus expert times the slice stride."""
    tensor = next(t for t in directory["tensors"] if t["name"] == name)
    dims = tensor["dims"]
    size = nbytes(tensor)
    if ("_exps." not in name or len(dims) != 3 or min(dims) <= 0 or
            not size or size % dims[2] or not 0 <= expert < dims[2]):
        raise ValueError(f"invalid expert slice for {name}, expert {expert}")
    stride = size // dims[2]
    start = directory["data_offset"] + tensor["offset"] + expert * stride
    if start + stride > directory["file_size"]:
        raise ValueError(f"{name} expert slice exceeds shard")
    return start, start + stride


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gguf", type=Path, help="A GGUF shard; only the header and tensor directory are read")
    args = parser.parse_args()
    with args.gguf.open("rb", buffering=0) as handle:
        report = validate(read_directory(handle))
    print(json.dumps(report, indent=2))
    return int(bool(report["hard"]))


if __name__ == "__main__":
    raise SystemExit(main())
