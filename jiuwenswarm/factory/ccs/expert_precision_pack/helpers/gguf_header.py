"""Read a GGUF header (metadata and tensor table) with the standard library, never the tensor data.

`gguf-py` maps the whole file; for a model larger than memory use this reader, which reads only the
header bytes. A tensor's data offset is relative to the start of the data section.
"""
import struct
import sys

MAGIC = b"GGUF"
SCALAR = {0: "<B", 1: "<b", 2: "<H", 3: "<h", 4: "<I", 5: "<i", 6: "<f", 7: "<?", 10: "<Q", 11: "<q", 12: "<d"}
# ggml type id -> (name, elements per block, bytes per block); ids from ggml/include/ggml.h and sizes from ggml-common.h.
GGML_TYPES = {
    0: ("f32", 1, 4), 1: ("f16", 1, 2), 24: ("i8", 1, 1), 25: ("i16", 1, 2), 26: ("i32", 1, 4), 27: ("i64", 1, 8),
    28: ("f64", 1, 8), 2: ("q4_0", 32, 18), 3: ("q4_1", 32, 20), 6: ("q5_0", 32, 22),
    7: ("q5_1", 32, 24), 8: ("q8_0", 32, 34), 10: ("q2_k", 256, 84), 11: ("q3_k", 256, 110),
    12: ("q4_k", 256, 144), 13: ("q5_k", 256, 176), 14: ("q6_k", 256, 210), 16: ("iq2_xxs", 256, 66),
    17: ("iq2_xs", 256, 74), 18: ("iq3_xxs", 256, 98), 19: ("iq1_s", 256, 50), 20: ("iq4_nl", 32, 18),
    21: ("iq3_s", 256, 110), 22: ("iq2_s", 256, 82), 23: ("iq4_xs", 256, 136), 29: ("iq1_m", 256, 56),
    30: ("bf16", 1, 2), 39: ("mxfp4", 32, 17), 40: ("nvfp4", 64, 36),
}
TYPE_ID = {name: tid for tid, (name, _, _) in GGML_TYPES.items()}


def tensor_nbytes(tensor):
    """Bytes of a tensor from its ggml shape and type name."""
    n = 1
    for dim in tensor["shape"]:
        n *= dim
    return type_nbytes(tensor["type"], n)


def type_nbytes(type_name, n_elements):
    _, block, size = GGML_TYPES[TYPE_ID[type_name]]
    if n_elements % block:
        raise ValueError(f"{n_elements} elements is not a whole number of {type_name} blocks of {block}")
    return n_elements // block * size


class Reader:
    def __init__(self, handle):
        self.handle = handle

    def take(self, size):
        data = self.handle.read(size)
        if len(data) != size:
            raise ValueError("GGUF header is truncated")
        return data

    def unpack(self, fmt):
        return struct.unpack(fmt, self.take(struct.calcsize(fmt)))[0]

    def string(self):
        length = self.unpack("<Q")
        if length > 1 << 24:
            raise ValueError("GGUF string length is implausible")
        return self.take(length).decode("utf-8", errors="replace")

    def value(self, vtype, keep_arrays):
        if vtype in SCALAR:
            return self.unpack(SCALAR[vtype])
        if vtype == 8:
            return self.string()
        if vtype == 9:
            etype, count = self.unpack("<I"), self.unpack("<Q")
            items = [self.value(etype, keep_arrays) for _ in range(count)]
            return items if keep_arrays else {"array_of": etype, "count": count}
        raise ValueError(f"unknown GGUF value type {vtype}")


def read_header(path, keep_arrays=False):
    """Return {version, alignment, data_start, metadata, tensors}; tensors are dicts of name, shape (ggml order), type, offset.

    Arrays are summarized as {"array_of", "count"} unless keep_arrays is True or a key prefix they start with."""
    with open(path, "rb", buffering=1 << 20) as handle:
        reader = Reader(handle)
        if reader.take(4) != MAGIC:
            raise ValueError("not a GGUF file")
        version = reader.unpack("<I")
        n_tensors, n_kv = reader.unpack("<Q"), reader.unpack("<Q")
        metadata = {}
        for _ in range(n_kv):
            key = reader.string()
            keep = keep_arrays is True or (bool(keep_arrays) and key.startswith(keep_arrays))
            metadata[key] = reader.value(reader.unpack("<I"), keep)
        tensors = []
        for _ in range(n_tensors):
            name = reader.string()
            shape = [reader.unpack("<Q") for _ in range(reader.unpack("<I"))]
            tid = reader.unpack("<I")
            offset = reader.unpack("<Q")
            tensors.append({"name": name, "shape": shape, "type": GGML_TYPES.get(tid, (f"type{tid}", 1, 0))[0],
                            "type_id": tid, "offset": offset})
        alignment = int(metadata.get("general.alignment", 32))
        data_start = (handle.tell() + alignment - 1) // alignment * alignment
        return {"version": version, "alignment": alignment, "data_start": data_start,
                "metadata": metadata, "tensors": tensors}


if __name__ == "__main__":
    import json
    print(json.dumps(read_header(sys.argv[1]), default=str)[:4000])
