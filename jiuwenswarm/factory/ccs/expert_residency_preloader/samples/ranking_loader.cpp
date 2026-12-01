#include <algorithm>
#include <cmath>
#include <cstdint>
#include <vector>

struct llama_preload_entry {
    int32_t layer;
    int32_t expert_id;
    double  frequency;
};

size_t llama_expert_preload_slot_budget(size_t total_cache_slots, double max_preload_share) {
    if (total_cache_slots <= 1) {
        return 0;
    }
    const double clamped = std::min(0.80, std::max(0.05, max_preload_share));
    const size_t budget = static_cast<size_t>( std::floor(static_cast<double>(total_cache_slots) * clamped) );
    return std::min(budget, total_cache_slots - 1); // reserve >= 1 warming_headroom_slots
}
