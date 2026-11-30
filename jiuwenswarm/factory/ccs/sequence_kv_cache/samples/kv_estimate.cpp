// Illustration to adapt: estimate KV bytes from per-layer widths and clamp n_ctx in padded steps.
#include <cstddef>
#include <vector>

struct layer_width { std::size_t n_embd_k_row_bytes; std::size_t n_embd_v_row_bytes; };  // ggml_row_size results

constexpr std::size_t pad_cells = 256;   // GGML_PAD(n_ctx, 256)

std::size_t bytes_per_cell(const std::vector<layer_width> & layers) {
    std::size_t total = 0;
    for (const auto & l : layers) total += l.n_embd_k_row_bytes + l.n_embd_v_row_bytes;
    return total;
}

// Largest padded n_ctx at or below the request whose estimate fits the admitted bytes, or 0.
std::size_t admit_n_ctx(const std::vector<layer_width> & layers, std::size_t requested, std::size_t admitted_bytes) {
    const std::size_t per_cell = bytes_per_cell(layers);
    std::size_t n = (requested + pad_cells - 1) / pad_cells * pad_cells;
    while (n > 0 && per_cell * n > admitted_bytes) n -= pad_cells;
    return n;
}
