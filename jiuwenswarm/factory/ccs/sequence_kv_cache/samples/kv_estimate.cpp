// Illustration: clamp the stock-normalized request. The caller measures real KV bytes after creation.
#include <algorithm>
#include <cstddef>
#include <limits>

std::size_t admit_n_ctx(std::size_t requested, std::size_t per_cell,
                        std::size_t fixed_bytes, std::size_t grant,
                        std::size_t streams, std::size_t padding) {
    if (!per_cell || fixed_bytes >= grant || !streams || !padding ||
        streams > std::numeric_limits<std::size_t>::max() / padding) return 0;
    // Use one stream for unified KV and n_seq_max for independently padded streams.
    const auto step = streams * padding;
    const auto cells = std::min(requested, (grant - fixed_bytes) / per_cell);
    return cells / step * step;
}
