"""KV cache byte arithmetic and context admission for a byte budget."""
import argparse
import json

PAD = 256   # GGML_PAD(n_ctx, 256) in llama-context.cpp

# (type size in bytes, elements per block) of the cache types `-ctk` and `-ctv` accept.
ROW = {"f32": (4, 1), "f16": (2, 1), "bf16": (2, 1), "q8_0": (34, 32), "q4_0": (18, 32), "q4_1": (20, 32),
       "q5_0": (22, 32), "q5_1": (24, 32), "iq4_nl": (18, 32)}


def row_bytes(kind, n_elements):
    """ggml_row_size: whole blocks only."""
    size, block = ROW[kind]
    if n_elements % block:
        raise ValueError(f"{n_elements} is not a multiple of the {kind} block size {block}")
    return n_elements // block * size


def bytes_per_cell(layers, type_k="f16", type_v="f16"):
    """layers: list of (n_embd_k_gqa, n_embd_v_gqa). Layers without a V cache pass 0."""
    total = 0
    for n_k, n_v in layers:
        total += row_bytes(type_k, n_k) + (row_bytes(type_v, n_v) if n_v else 0)
    return total


def kv_bytes(layers, n_ctx, type_k="f16", type_v="f16"):
    return bytes_per_cell(layers, type_k, type_v) * n_ctx


def pad(n):
    return -(-n // PAD) * PAD


def admit_n_ctx(layers, requested_n_ctx, admitted_bytes, n_seq_max=1, kv_unified=True, type_k="f16", type_v="f16"):
    """Largest padded n_ctx that fits the admitted bytes, at most the request. Returns (n_ctx, kv_bytes).

    Without a unified cache each sequence gets n_ctx / n_seq_max padded to 256 cells, as the context constructor does.
    """
    per_cell = bytes_per_cell(layers, type_k, type_v)

    if requested_n_ctx < 0 or admitted_bytes < 0 or n_seq_max < 1:
        raise ValueError("invalid context, grant or stream count")
    normalized = pad(requested_n_ctx)
    step = PAD
    if not kv_unified:
        normalized = pad(normalized // n_seq_max) * n_seq_max
        step *= n_seq_max
    if not per_cell:
        return 0, 0
    cells = min(normalized, admitted_bytes // per_cell) // step * step
    return cells, cells * per_cell


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--layers", type=int, required=True)
    parser.add_argument("--n-embd-k", type=int, required=True, help="K elements per layer and cell (n_embd_k_gqa)")
    parser.add_argument("--n-embd-v", type=int, required=True, help="V elements per layer and cell; 0 for none")
    parser.add_argument("--n-ctx", type=int, required=True)
    parser.add_argument("--admitted-bytes", type=int, required=True)
    parser.add_argument("--n-seq-max", type=int, default=1)
    parser.add_argument("--no-unified", action="store_true")
    parser.add_argument("--type-k", default="f16", choices=sorted(ROW))
    parser.add_argument("--type-v", default="f16", choices=sorted(ROW))
    args = parser.parse_args()
    layers = [(args.n_embd_k, args.n_embd_v)] * args.layers
    n_ctx, size = admit_n_ctx(layers, args.n_ctx, args.admitted_bytes, args.n_seq_max, not args.no_unified,
                              args.type_k, args.type_v)
    print(json.dumps({"n_ctx_requested": args.n_ctx, "n_ctx_admitted": n_ctx, "kv_bytes": size}))
    return int(n_ctx == 0)


if __name__ == "__main__":
    raise SystemExit(main())
