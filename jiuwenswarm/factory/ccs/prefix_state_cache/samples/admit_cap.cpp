// Illustration to adapt: clamp the requested cache cap to admitted bytes; never leave it unbounded.
#include <algorithm>
#include <cstddef>
#include <cstdint>

struct admission {
    std::size_t free_bytes;      // ledger grant, or free memory from the backend device query
    std::size_t headroom_bytes;  // 4 GiB when there is no ledger
};

// requested_mib < 0 means "no limit" in stock; under the gate it becomes the admitted cap.
std::size_t effective_cap_bytes(std::int64_t requested_mib, std::size_t default_mib, const admission & a) {
    const std::size_t admitted = a.free_bytes > a.headroom_bytes ? a.free_bytes - a.headroom_bytes : 0;
    const std::size_t requested = requested_mib < 0 ? admitted
                                  : (std::size_t) (requested_mib > 0 ? requested_mib : (std::int64_t) default_mib) * 1024 * 1024;
    return std::min(requested, admitted);
}
