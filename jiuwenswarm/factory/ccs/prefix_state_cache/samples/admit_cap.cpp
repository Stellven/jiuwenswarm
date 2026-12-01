// Illustration: clamp an explicit request against a finite host grant.
// Resolve an absent setting before calling. Stock zero disables and -1 requests the grant.
#include <algorithm>
#include <cstddef>
#include <cstdint>
#include <stdexcept>

std::size_t effective_cap(std::int64_t requested_mib, std::size_t granted_bytes) {
    if (requested_mib == -1) return granted_bytes;
    if (requested_mib < 0) throw std::invalid_argument("invalid prefix cache request");
    if (static_cast<std::uint64_t>(requested_mib) > granted_bytes / (1u << 20))
        return granted_bytes;
    return static_cast<std::size_t>(requested_mib) << 20;
}
