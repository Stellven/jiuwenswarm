// Illustration to adapt: the per-expert slice arithmetic the stock copy path and the index must agree on.
#include <cstddef>
#include <utility>

// stride = ggml_nbytes(tensor) / ne[2]; slice e starts at tensor_offset + e * stride.
std::pair<std::size_t, std::size_t> expert_range(std::size_t tensor_offset, std::size_t tensor_nbytes,
                                                  std::size_t n_expert, std::size_t expert) {
    const std::size_t stride = tensor_nbytes / n_expert;
    const std::size_t begin  = tensor_offset + expert * stride;
    return {begin, begin + stride};
}
