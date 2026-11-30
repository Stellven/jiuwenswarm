"""Reference model of the bank id remap and combine, for replaying a candidate's arithmetic.

Bank 0 is the cold bank and bank 1 the hot bank. A bank holds `n_bank` expert slots followed by `n_zero` all-zero
slots. `GGML_OP_MUL_MAT_ID` skips an id of -1 on the CPU backend only at the pin (the CUDA kernels index the matrix
with the id), and the CUDA MMQ id helper finds one slot per expert per token. A slot of a token that selects an
expert of the other bank therefore reads a distinct zero slot, and the two bank outputs add exactly.
"""
import argparse
import json
from pathlib import Path

COLD, HOT = 0, 1


def build_map(hot_experts, n_expert):
    """Expert -> (bank, slot): slots follow ascending expert id inside each bank."""
    hot = sorted(set(hot_experts))
    if any(e < 0 or e >= n_expert for e in hot):
        raise ValueError("hot expert out of range")
    hot_set, mapping, counts = set(hot), [], [0, 0]
    for expert in range(n_expert):
        bank = HOT if expert in hot_set else COLD
        mapping.append((bank, counts[bank]))
        counts[bank] += 1
    return mapping, counts


def remap_token(ids, mapping, counts, n_zero):
    """Per-bank ids of one token. Returns {bank: [slot, ...]} with one entry per selected slot."""
    if n_zero < len(ids):
        raise ValueError("n_zero must be at least n_expert_used")
    out = {COLD: [], HOT: []}
    zero_next = {COLD: counts[COLD], HOT: counts[HOT]}
    for expert in ids:
        bank, slot = mapping[expert]
        for other in (COLD, HOT):
            if other == bank:
                out[other].append(slot)
            else:
                out[other].append(zero_next[other])
                zero_next[other] += 1
    return out


def bank_matmul(rows, vec, slots):
    """mul_mat_id on one bank: rows[slot] is a matrix (list of rows); a slot past the bank is all zero."""
    result = []
    width = len(rows[0]) if rows else 0
    for slot in slots:
        if slot < len(rows):
            result.append([sum(w * x for w, x in zip(row, vec)) for row in rows[slot]])
        else:
            result.append([0.0] * width)
    return result


def combine(mats, ids, mapping, counts, vec, n_zero):
    """Two-bank result of one token, to compare with the single-bank result mats[expert] @ vec."""
    banks = {COLD: [], HOT: []}
    for expert in range(len(mats)):
        banks[mapping[expert][0]].append(mats[expert])
    remapped = remap_token(ids, mapping, counts, n_zero)
    cold = bank_matmul(banks[COLD], vec, remapped[COLD]) if banks[COLD] else None
    hot = bank_matmul(banks[HOT], vec, remapped[HOT]) if banks[HOT] else None
    if cold is None or hot is None:
        return cold or hot
    return [[c + h for c, h in zip(rc, rh)] for rc, rh in zip(cold, hot)]


def single_bank(mats, ids, vec):
    return bank_matmul(mats, vec, ids)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--n-expert", type=int, required=True)
    parser.add_argument("--hot", type=int, nargs="*", default=[])
    parser.add_argument("--ids", type=int, nargs="+", required=True, help="Selected experts of one token")
    parser.add_argument("--out", type=Path)
    args = parser.parse_args()
    mapping, counts = build_map(args.hot, args.n_expert)
    result = {"counts": {"cold": counts[COLD], "hot": counts[HOT]},
              "remapped": remap_token(args.ids, mapping, counts, len(args.ids))}
    text = json.dumps(result)
    if args.out:
        args.out.write_text(text + "\n")
    print(text)


if __name__ == "__main__":
    main()
