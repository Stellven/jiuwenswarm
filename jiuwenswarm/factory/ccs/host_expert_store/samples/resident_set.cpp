// Illustration: preflight one whole-expert miss before selecting or touching victims.
// The caller tracks hit counts and recency, and commits advice and ownership together.
#include <cstddef>

enum class decision { admit, oversize, pinned_full };

decision may_admit(std::size_t expert_bytes, std::size_t budget, std::size_t protected_bytes) {
    if (expert_bytes > budget) return decision::oversize;
    if (protected_bytes > budget || expert_bytes > budget - protected_bytes)
        return decision::pinned_full;
    return decision::admit;
}
