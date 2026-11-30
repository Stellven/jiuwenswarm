// Illustration to adapt: per-bank ids of one token. A slot whose expert lives in the other bank reads a distinct zero
// slot of this bank, never -1: the CUDA mul_mat_id kernels index the matrix with the id.
#include <cstdint>
#include <vector>

struct expert_slot { int32_t bank; int32_t slot; };   // one row of the pack's expert_bank_map tensor

// ids: the n_used experts the router selected for one token. n_bank: real experts in `bank`. Returns n_used slots.
// Zero slots are n_bank .. n_bank + n_zero - 1 and must number at least n_used (the MoE cache's own rule).
std::vector<int32_t> bank_ids(const std::vector<int32_t> & ids, const std::vector<expert_slot> & map, int32_t bank, int32_t n_bank) {
    std::vector<int32_t> out(ids.size());
    int32_t next_zero = n_bank;
    for (size_t k = 0; k < ids.size(); ++k) {
        const expert_slot & s = map[ids[k]];
        out[k] = s.bank == bank ? s.slot : next_zero++;
    }
    return out;
}
