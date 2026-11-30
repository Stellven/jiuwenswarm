"""Read a GGUF tensor directory and validate the byte ranges a checkpoint reader indexes."""
import argparse
import json
from pathlib import Path
import struct

# (bytes per block, elements per block) for the formats a Spark checkpoint uses.
TYPES = {0: (4, 1), 1: (2, 1), 2: (18, 32), 8: (34, 32), 12: (144, 256), 14: (210, 256),
         16: (66, 256), 26: (4, 1), 30: (2, 1), 39: (17, 32)}
SCALARS = {0: "B", 1: "b", 2: "H", 3: "h", 4: "I", 5: "i", 6: "f", 7: "?", 10: "Q", 11: "q", 12: "d"}


class Reader:
    def __init__(self, data):
        self.data, self.pos = data, 0

    def take(self, fmt):
        size = struct.calcsize(fmt)
        if self.pos + size > len(self.data):
            raise ValueError("truncated GGUF header")
        value = struct.unpack_from("<" + fmt, self.data, self.pos)[0]
        self.pos += size
        return value

    def string(self):
        length = self.take("Q")
        if self.pos + length > len(self.data):
            raise ValueError("truncated GGUF string")
        text = self.data[self.pos:self.pos + length].decode("utf-8", "replace")
        self.pos += length
        return text

    def value(self, kind):
        if kind == 8:
            return self.string()
        if kind == 9:
            inner, count = self.take("I"), self.take("Q")
            return [self.value(inner) for _ in range(count)]
        return self.take(SCALARS[kind])


def read_directory(data, file_size=None):
    """Parse the header and tensor infos of a GGUF v2 or v3 buffer."""
    reader = Reader(data)
    if data[:4] != b"GGUF":
        raise ValueError("not a GGUF file")
    reader.pos = 4
    version, n_tensors, n_kv = reader.take("I"), reader.take("Q"), reader.take("Q")
    alignment = 32
    for _ in range(n_kv):
        key, kind = reader.string(), reader.take("I")
        value = reader.value(kind)
        if key == "general.alignment":
            alignment = int(value)
    tensors = []
    for _ in range(n_tensors):
        name = reader.string()
        dims = [reader.take("Q") for _ in range(reader.take("I"))]
        tensors.append({"name": name, "dims": dims, "type": reader.take("I"), "offset": reader.take("Q")})
    data_offset = -(-reader.pos // alignment) * alignment
    return {"version": version, "alignment": alignment, "data_offset": data_offset, "tensors": tensors,
            "file_size": len(data) if file_size is None else file_size}


def nbytes(tensor):
    """Byte size of a tensor, or None for a type this helper does not know."""
    if tensor["type"] not in TYPES:
        return None
    block, per_block = TYPES[tensor["type"]]
    elements = 1
    for dim in tensor["dims"]:
        elements *= dim
    if elements % per_block:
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
    size, count = nbytes(tensor), tensor["dims"][-1]
    stride = size // count
    start = directory["data_offset"] + tensor["offset"] + expert * stride
    return start, start + stride


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("gguf", type=Path, help="A GGUF shard; only the header and tensor directory are read")
    args = parser.parse_args()
    with args.gguf.open("rb") as handle:
        head = handle.read(64 << 20)
    report = validate(read_directory(head, args.gguf.stat().st_size))
    print(json.dumps(report, indent=2))
    return int(bool(report["hard"]))


if __name__ == "__main__":
    raise SystemExit(main())
