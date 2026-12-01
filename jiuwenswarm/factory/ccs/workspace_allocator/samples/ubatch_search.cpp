// Illustration: the caller owns the no-throw boundary around this search and stock recovery.
#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <optional>
#include <stdexcept>

template<class Measure>
std::uint32_t admit_ubatch(std::uint32_t batch, std::uint32_t requested,
                           std::size_t budget, Measure measure) {
    for (auto u = std::min(requested, batch); u >= 32; --u) {
        if (batch % u) continue;
        // A disengaged optional signals a failed measurement, never zero-byte demand.
        std::optional<std::size_t> bytes = measure(u);
        if (!bytes) throw std::runtime_error("workspace measurement failed");
        if (budget && *bytes <= budget) return u;
    }
    return 0;
}
