// Illustration to adapt: INFO signatures for decision and teardown, visible at -lv 4.
#include <cstddef>
#include <cstdio>

// The engine defines LOG_INF in its own header; this stand-in is for syntax only.
#define LOG_INF(...) std::fprintf(stderr, __VA_ARGS__)

void first_decision(bool gate_set, bool admitted, const char * reason, std::size_t cap_mib, const char * policy) {
    if (!gate_set) return;
    if (admitted) {
        LOG_INF("prefix_state_cache: active cap_mib=%zu policy=%s\n", cap_mib, policy);
    } else {
        LOG_INF("prefix_state_cache: inactive (%s)\n", reason);
    }
}

// Supply real counters only after every reader of the component's state has retired.
void report_stats(bool gate_set, std::size_t saves, std::size_t hits, std::size_t misses, std::size_t evictions, std::size_t tokens_reused, std::size_t peak_bytes) {
    if (!gate_set) return;
    LOG_INF("prefix_state_cache: stats saves=%zu hits=%zu misses=%zu evictions=%zu tokens_reused=%zu peak_bytes=%zu\n",
        saves, hits, misses, evictions, tokens_reused, peak_bytes);
}
