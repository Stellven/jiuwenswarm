// Illustration to adapt: counters touched only after the cached gate is true.
#include <atomic>
#include <cstddef>

struct path_counters {
    std::atomic<std::size_t> calls{0}, vector_path{0}, tile_path{0}, fallback_path{0}, switch_changed{0};
};

inline path_counters & counters() {
    static path_counters c;
    return c;
}

enum class path { vector, tile, fallback };

// `enabled` is the cached gate; with it false this function must never be reached.
inline void count_decision(bool enabled, path taken, bool differs_from_stock) {
    if (!enabled) return;
    auto & c = counters();
    c.calls.fetch_add(1, std::memory_order_relaxed);
    switch (taken) {
        case path::vector:   c.vector_path.fetch_add(1, std::memory_order_relaxed); break;
        case path::tile:     c.tile_path.fetch_add(1, std::memory_order_relaxed); break;
        case path::fallback: c.fallback_path.fetch_add(1, std::memory_order_relaxed); break;
    }
    if (differs_from_stock) c.switch_changed.fetch_add(1, std::memory_order_relaxed);
}
