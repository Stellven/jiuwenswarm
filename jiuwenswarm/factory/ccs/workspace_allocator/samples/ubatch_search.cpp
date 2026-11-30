// Illustration to adapt: lower n_ubatch to the largest divisor of n_batch whose measured size fits.
#include <cstddef>
#include <cstdint>
#include <functional>

// measure(n_ubatch) returns the measure-only size in bytes (ggml_backend_sched_reserve_size summed over the pool).
std::uint32_t admit_ubatch(std::uint32_t n_batch, std::uint32_t n_ubatch, std::size_t budget_bytes,
                           const std::function<std::size_t(std::uint32_t)> & measure,
                           std::uint32_t floor_tokens = 32, int max_measurements = 8) {
    int measured = 0;
    for (std::uint32_t u = n_ubatch < n_batch ? n_ubatch : n_batch; u >= floor_tokens; --u) {
        if (n_batch % u != 0) continue;
        if (measured++ >= max_measurements) break;
        if (measure(u) <= budget_bytes) return u;
    }
    return 0;   // nothing fits: keep the stock request
}
