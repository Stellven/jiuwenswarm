"""Reference layout and toy kernel for four-row interleaved repack of a block format (IQ2_XXS shape)."""
import argparse
import json
import random
import struct

QS_BYTES = 64          # QK_K / 8 uint16 values per block_iq2_xxs
D_BYTES = 2            # one ggml_half scale
BLOCK = D_BYTES + QS_BYTES
ROWS = 4


def make_rows(n_blocks, seed=1):
    rng = random.Random(seed)
    return [[bytes(rng.randrange(256) for _ in range(BLOCK)) for _ in range(n_blocks)] for _ in range(ROWS)]


def pack_block(blocks, interleave):
    """Four plain blocks (one per row) to one block_iq2_xxsx4: d[4] then qs interleaved by `interleave` bytes."""
    if len(blocks) != ROWS or interleave not in (4, 8) or QS_BYTES % (ROWS * interleave):
        raise ValueError("need four blocks and an interleave of 4 or 8")
    scales = b"".join(block[:D_BYTES] for block in blocks)
    qs = bytearray(ROWS * QS_BYTES)
    for chunk in range(ROWS * QS_BYTES // interleave):
        src_row, src_off = chunk % ROWS, (chunk // ROWS) * interleave
        qs[chunk * interleave:(chunk + 1) * interleave] = blocks[src_row][D_BYTES + src_off:D_BYTES + src_off + interleave]
    return scales + bytes(qs)


def unpack_block(packed, interleave):
    scales, qs = packed[:ROWS * D_BYTES], packed[ROWS * D_BYTES:]
    rows = [bytearray(scales[r * D_BYTES:(r + 1) * D_BYTES]) + bytearray(QS_BYTES) for r in range(ROWS)]
    for chunk in range(ROWS * QS_BYTES // interleave):
        row, off = chunk % ROWS, (chunk // ROWS) * interleave
        rows[row][D_BYTES + off:D_BYTES + off + interleave] = qs[chunk * interleave:(chunk + 1) * interleave]
    return [bytes(r) for r in rows]


def repack(rows, interleave):
    """rows: four lists of plain blocks. Returns the packed byte string; the layout is a permutation, so sizes match."""
    return b"".join(pack_block([rows[r][b] for r in range(ROWS)], interleave) for b in range(len(rows[0])))


def roundtrip(rows, interleave):
    packed = repack(rows, interleave)
    out = [[] for _ in range(ROWS)]
    step = ROWS * BLOCK
    for start in range(0, len(packed), step):
        for r, block in enumerate(unpack_block(packed[start:start + step], interleave)):
            out[r].append(block)
    return out == rows, len(packed)


def toy_value(block, j):
    """Toy dequantization: a signed byte times the half scale. Stands in for the real grid decode."""
    scale = struct.unpack("<e", block[:D_BYTES])[0]
    return scale * ((block[D_BYTES + j] ^ 0x80) - 0x80)


def gemv_plain(rows, activations):
    return [sum(toy_value(block, j) * activations[b * QS_BYTES + j] for b, block in enumerate(row) for j in range(QS_BYTES))
            for row in rows]


def gemv_repacked(packed, n_blocks, activations, interleave):
    step, out = ROWS * BLOCK, [0.0] * ROWS
    for b in range(n_blocks):
        for r, block in enumerate(unpack_block(packed[b * step:(b + 1) * step], interleave)):
            out[r] += sum(toy_value(block, j) * activations[b * QS_BYTES + j] for j in range(QS_BYTES))
    return out


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--blocks", type=int, default=3)
    parser.add_argument("--interleave", type=int, choices=(4, 8), default=8)
    args = parser.parse_args()
    rows = make_rows(args.blocks)
    same, size = roundtrip(rows, args.interleave)
    plain_bytes = ROWS * args.blocks * BLOCK
    print(json.dumps({"roundtrip_exact": same, "bytes_in": plain_bytes, "bytes_out": size}))
    return int(not (same and size == plain_bytes))


if __name__ == "__main__":
    raise SystemExit(main())
